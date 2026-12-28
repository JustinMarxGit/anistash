"""Download queue.

A batch is one show-season queued for download; it has one item per episode. Each
item is its own ani-cli run, so any set of episodes works, each can be retried on
its own, and one failure doesn't stop the rest of the season. Items download to
local disk first and are then moved to the location, so a slow share never breaks
HLS fragment writes and Jellyfin never sees half-written files.
"""

import asyncio
import json
import logging
import os
import shutil
import time

from . import anicli, autotune, config, db, library, locations, mediaserver, postprocess
from .naming import episode_path

log = logging.getLogger("anistash.jobs")

ACTIVE = ("queued", "running")
_running: dict[int, asyncio.subprocess.Process | None] = {}
_tasks: set[asyncio.Task] = set()
_wake = asyncio.Event()
_phase: dict[int, str] = {}  # running item -> "download" (finding a stream, downloading) or "finishing"
_stopped: set[int] = set()  # running items whose current run was cancelled, even if they've been retried since
_ctl: autotune.Controller | None = None


class QueueError(Exception):
    pass


def now() -> int:
    return int(time.time())


def existing_episodes(location_id: int | None, series: str, season: int, title: str, episodes: list[str],
                      offset: int = 0) -> set[str]:
    """Episodes already on disk at the location, under the configured naming."""
    if not location_id:
        return set()
    try:
        row = locations.get(location_id)
    except locations.LocationError:
        return set()
    naming = db.get_setting("naming")
    listings: dict[str, set[str]] = {}  # one listing per folder instead of a lookup per episode (slow on shares)

    def present(path: str) -> bool:
        folder, name = os.path.split(path)
        if folder not in listings:
            try:
                listings[folder] = set(os.listdir(folder))
            except OSError:
                listings[folder] = set()
        return name in listings[folder]

    return {e for e in episodes
            if present(str(episode_path(row["path"], series, season, e, title, naming, offset)) + ".mp4")}


def enqueue(series_name: str, location_id: int, mode: str, quality: str, entries: list[dict],
            created_by: int | None = None, follow_id: int | None = None, always_skip_existing: bool = False,
            share_up: bool = True) -> dict:
    """Queues seasons. Each entry: {query, index, title, season, offset, episodes: [...]}.

    Episodes that are already queued, or already downloaded when skip_existing is on,
    are left out and counted in the result. With share_up=False the folders aren't looked at (a share
    that's down looks empty, or hangs); each episode is checked again when its turn comes.
    """
    series_name = series_name.strip()
    if not series_name:
        raise QueueError("Series name is required.")
    locations.get(location_id)
    if mode not in ("sub", "dub", "both"):
        raise QueueError("Mode must be sub, dub or both.")
    skip_existing = always_skip_existing or db.get_setting("skip_existing")
    added, skipped_queued, skipped_existing, batch_ids = 0, 0, 0, []
    for entry in entries:
        episodes = [str(e) for e in entry.get("episodes") or []]
        season = int(entry["season"])
        offset = int(entry.get("offset") or 0)
        if season < 0 or season > 99:
            raise QueueError("Season must be between 0 and 99.")
        if offset < 0 or offset > 5000:
            raise QueueError("Episode offset must be between 0 and 5000.")
        queued = {r["episode"] for r in db.query(
            "SELECT items.episode FROM items JOIN batches ON batches.id = items.batch_id "
            "WHERE batches.series_name = ? AND batches.season = ? AND batches.title = ? AND items.status IN ('queued', 'running')",
            (series_name, season, entry["title"]))}
        on_disk = (existing_episodes(location_id, series_name, season, entry["title"], episodes, offset)
                   if skip_existing and share_up else set())
        todo = [e for e in episodes if e not in queued and e not in on_disk]
        skipped_queued += len([e for e in episodes if e in queued])
        skipped_existing += len([e for e in episodes if e in on_disk and e not in queued])
        if not todo:
            continue
        with db.tx() as conn:
            position = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM batches").fetchone()[0]
            batch_id = conn.execute(
                "INSERT INTO batches (series_name, season, episode_offset, query, result_index, title, mode, quality, "
                "location_id, position, created_by, follow_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (series_name, season, offset, entry["query"], int(entry["index"]), entry["title"], mode, quality or "best",
                 location_id, position, created_by, follow_id, now()),
            ).lastrowid
            for i, episode in enumerate(todo):
                conn.execute(
                    "INSERT INTO items (batch_id, episode, position, updated_at) VALUES (?, ?, ?, ?)",
                    (batch_id, episode, i, now()),
                )
        added += len(todo)
        batch_ids.append(batch_id)
    _wake.set()
    return {"added": added, "skipped_queued": skipped_queued, "skipped_existing": skipped_existing, "batches": batch_ids}


_BOOT = f"{os.getpid()}.{time.time_ns()}"
FINISHED_SHOWN = 50


def revision() -> str:
    """Changes whenever anything in the database changes, so an unchanged queue poll can be
    answered without building the snapshot. (A change elsewhere only costs a full answer.)"""
    conn = db.connect()
    return f"{_BOOT}.{conn.execute('PRAGMA data_version').fetchone()[0]}.{conn.total_changes}"


def counts() -> dict:
    """Queued and running episodes, for the badge on the Downloads tab."""
    rows = db.query("SELECT status, COUNT(*) AS n FROM items WHERE status IN ('queued', 'running', 'done') GROUP BY status")
    found = {r["status"]: r["n"] for r in rows}
    # done: so open pages can celebrate when an episode finishes
    return {"queued": found.get("queued", 0), "running": found.get("running", 0), "done": found.get("done", 0)}


def snapshot() -> list[dict]:
    """Active downloads plus the newest finished ones."""
    batches = db.query(
        "SELECT batches.*, locations.name AS location_name, users.username AS owner FROM batches "
        "LEFT JOIN locations ON locations.id = batches.location_id "
        "LEFT JOIN users ON users.id = batches.created_by "
        "WHERE EXISTS (SELECT 1 FROM items WHERE items.batch_id = batches.id AND items.status IN ('queued', 'running')) "
        "OR batches.id IN (SELECT id FROM batches b WHERE NOT EXISTS (SELECT 1 FROM items WHERE items.batch_id = b.id "
        "AND items.status IN ('queued', 'running')) ORDER BY b.id DESC LIMIT ?) "
        "ORDER BY position", (FINISHED_SHOWN,))
    ids = [b["id"] for b in batches]
    items = db.query("SELECT id, batch_id, episode, status, progress, detail, error, dest, quality FROM items "
                     f"WHERE batch_id IN ({','.join('?' * len(ids))}) ORDER BY position, id", ids) if ids else []
    by_batch: dict[int, list] = {}
    for item in items:
        by_batch.setdefault(item["batch_id"], []).append(dict(item))
    result = []
    for b in batches:
        its = by_batch.get(b["id"], [])
        counts = {s: sum(1 for i in its if i["status"] == s) for s in ("queued", "running", "done", "failed", "cancelled", "skipped")}
        result.append({
            "id": b["id"], "series_name": b["series_name"], "season": b["season"], "offset": b["episode_offset"],
            "title": b["title"],
            "mode": b["mode"], "quality": b["quality"], "location": b["location_name"], "warning": b["warning"],
            "created_at": b["created_at"], "created_by": b["created_by"], "owner": b["owner"] or "",
            "follow_id": b["follow_id"], "scanned_at": b["scanned_at"], "scanned_with": b["scanned_with"],
            "items": its, "counts": counts,
            "active": counts["queued"] + counts["running"] > 0,
        })
    return result


def _set_item(item_id: int, **fields) -> None:
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE items SET {cols} WHERE id = ?", (*fields.values(), item_id))


def _settle(item_id: int, **fields) -> None:
    """The result of a run. Not for an item that was cancelled and queued again meanwhile: that waits for its own run."""
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE items SET {cols} WHERE id = ? AND status IN ('running', 'cancelled')", (*fields.values(), item_id))


def cancel_item(item_id: int) -> None:
    proc = _running.get(item_id)
    if item_id in _running:
        _stopped.add(item_id)
    db.execute("UPDATE items SET status = 'cancelled', detail = '' WHERE id = ? AND status IN ('queued', 'running')", (item_id,))
    if proc and proc.returncode is None:
        anicli._kill(proc)


def cancel_batch(batch_id: int) -> None:
    for row in db.query("SELECT id FROM items WHERE batch_id = ? AND status IN ('queued', 'running')", (batch_id,)):
        cancel_item(row["id"])


def retry_item(item_id: int) -> None:
    db.execute("UPDATE items SET status = 'queued', progress = 0, error = '', detail = '', updated_at = ? "
               "WHERE id = ? AND status IN ('failed', 'cancelled')", (now(), item_id))
    db.execute("UPDATE batches SET notified = 0, warning = '' WHERE id = (SELECT batch_id FROM items WHERE id = ?)", (item_id,))
    _wake.set()


def retry_batch(batch_id: int) -> None:
    for row in db.query("SELECT id FROM items WHERE batch_id = ? AND status IN ('failed', 'cancelled')", (batch_id,)):
        retry_item(row["id"])


def move(table: str, row_id: int, direction: str) -> None:
    """Swaps a batch (or an item within its batch) with its neighbour."""
    if table not in ("batches", "items") or direction not in ("up", "down"):
        raise QueueError("Bad move.")
    row = db.query_one(f"SELECT * FROM {table} WHERE id = ?", (row_id,))
    if not row:
        raise QueueError("Not found.")
    scope, params = ("", ()) if table == "batches" else ("AND batch_id = ?", (row["batch_id"],))
    cmp, order = ("<", "DESC") if direction == "up" else (">", "ASC")
    other = db.query_one(
        f"SELECT id, position FROM {table} WHERE (position {cmp} ? OR (position = ? AND id {cmp} ?)) {scope} "
        f"ORDER BY position {order}, id {order} LIMIT 1",
        (row["position"], row["position"], row_id, *params))
    if not other:
        return
    with db.tx() as conn:
        a, b = row["position"], other["position"]
        if a == b:
            b = a + (-0.5 if direction == "up" else 0.5)
        conn.execute(f"UPDATE {table} SET position = ? WHERE id = ?", (b, row_id))
        conn.execute(f"UPDATE {table} SET position = ? WHERE id = ?", (a, other["id"]))


def _remember_for_follows(conn, batch_ids: list[int]) -> None:
    """A follow knows which episodes it already dealt with from its downloads. Before those are deleted
    it notes them down, or it would queue what you cancelled (or watched and deleted) all over again."""
    for batch_id in batch_ids:
        row = conn.execute("SELECT follows.id, follows.skip_episodes FROM batches JOIN follows ON follows.id = batches.follow_id "
                           "WHERE batches.id = ?", (batch_id,)).fetchone()
        if not row:
            continue
        handled = [r[0] for r in conn.execute("SELECT episode FROM items WHERE batch_id = ? AND status != 'failed'", (batch_id,))]
        skip = list(dict.fromkeys(json.loads(row[1]) + handled))
        conn.execute("UPDATE follows SET skip_episodes = ? WHERE id = ?", (json.dumps(skip), row[0]))


def clear_finished(user_id: int | None = None) -> int:
    """Removes finished batches: everyone's (user_id None) or only that user's."""
    with db.tx() as conn:
        done = [r[0] for r in conn.execute(
            "SELECT id FROM batches WHERE NOT EXISTS (SELECT 1 FROM items WHERE items.batch_id = batches.id "
            "AND items.status IN ('queued', 'running')) AND (? IS NULL OR created_by = ?)", (user_id, user_id))]
        _remember_for_follows(conn, done)
        conn.executemany("DELETE FROM items WHERE batch_id = ?", [(i,) for i in done])
        conn.executemany("DELETE FROM batches WHERE id = ?", [(i,) for i in done])
    return len(done)


def remove_batch(batch_id: int) -> None:
    cancel_batch(batch_id)
    with db.tx() as conn:
        _remember_for_follows(conn, [batch_id])
        conn.execute("DELETE FROM items WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))


TICK = 5  # seconds between speed samples

# Locations whose share is down while AniStash reconnects it: their episodes wait, others go ahead
SHARE_WAIT = 30
_paused: dict[int, float] = {}


class _Waiting(Exception):
    pass


def auto() -> bool:
    return db.get_setting("concurrency") == "auto"


def controller() -> autotune.Controller:
    global _ctl
    if _ctl is None:
        _ctl = autotune.Controller(start=db.get_setting("auto_best") or 2)
    return _ctl


def _queued(limit: int):
    paused = [loc for loc, until in _paused.items() if until > time.monotonic()]
    skip = f"AND batches.location_id NOT IN ({','.join('?' * len(paused))}) " if paused else ""
    if _running:  # retried while its cancelled run is still winding down: that has to finish first
        skip += f"AND items.id NOT IN ({','.join('?' * len(_running))}) "
    return db.query(
        "SELECT items.*, batches.query, batches.result_index, batches.title, batches.mode, batches.quality AS wanted_quality, "
        "batches.series_name, batches.season, batches.episode_offset, batches.location_id, batches.follow_id FROM items JOIN batches ON batches.id = items.batch_id "
        f"WHERE items.status = 'queued' {skip}ORDER BY batches.position, batches.id, items.position, items.id LIMIT ?",
        (*paused, *_running, limit))


def _finished_sizes():
    return db.query("SELECT items.batch_id, batches.mode, items.bytes FROM items JOIN batches ON batches.id = items.batch_id "
                    "WHERE items.status = 'done' AND items.bytes > 0 ORDER BY items.id DESC LIMIT 300")


def _next_item():
    """Queue order; in Auto, the biggest job first so everything finishes soonest."""
    if not auto():
        rows = _queued(1)
        return rows[0] if rows else None
    rows = _queued(500)
    return autotune.biggest_first(rows, autotune.estimates(rows, _finished_sizes()))


def _set_phase(item_id: int, phase: str) -> None:
    _phase[item_id] = phase
    if phase == "finishing":
        _wake.set()  # in Auto, the line is free for the next episode while this one converts and copies


def speed() -> dict:
    """How the downloads are going, for the line at the top of Downloads."""
    ctl = controller()
    rate = ctl.speed()
    rows = db.query("SELECT items.id, items.batch_id, items.status, batches.mode FROM items "
                    "JOIN batches ON batches.id = items.batch_id WHERE items.status IN ('queued', 'running') LIMIT 2000")
    sizes = autotune.estimates(rows, _finished_sizes())
    left = sum(sizes[r["id"]] if r["status"] == "queued"
               else max(sizes[r["id"]] - autotune.downloaded(r["id"]), sizes[r["id"]] * 0.05) for r in rows)
    downloading = sum(1 for i in _running if _phase.get(i, "download") == "download")
    return {"auto": auto(), "at_once": ctl.n if auto() else int(db.get_setting("concurrency") or 1),
            "downloading": downloading, "bytes_per_s": round(rate),
            "eta_s": round(left / rate) if rate > 1024 and left else None}


async def _share_ready(location) -> None:
    """Raises unless the location's share is up, remounting it when a try is due."""
    share = await locations.ensure(location["id"])
    if share == "gave_up":
        raise locations.LocationError(locations.down_message(locations.get(location["id"])))
    if share == "waiting":
        raise _Waiting()


async def _wait_for_share(item_id: int, location) -> None:
    """The share can drop during a long download: wait for it rather than lose the episode."""
    while True:
        try:
            return await _share_ready(location)
        except _Waiting:
            _set_item(item_id, detail=f"Waiting for {location['name']} to reconnect…")
            await asyncio.sleep(SHARE_WAIT)
            if _cancelled(item_id):
                raise asyncio.CancelledError()


def _move_into_place(outputs: list[tuple[str, str]], target_base: str, location=None) -> str:
    """Moves finished files to target_base + suffix. Returns the video's final path."""
    if location is not None and not locations.is_mounted(location):
        # Creating the folders now would put the episode on this machine's own disk, under the empty mount point
        raise locations.LocationError(f"{location['name']} disconnected before the episode could be moved there.")
    os.makedirs(os.path.dirname(target_base), exist_ok=True)
    video = ""
    for src, suffix in outputs:
        dest = target_base + suffix
        partial = dest + ".partial"
        shutil.copyfile(src, partial)
        os.replace(partial, dest)  # the media server never sees a half-copied file
        os.remove(src)
        if suffix == ".mp4":
            video = dest
    return video


async def _download_best(item, index: int, dub: bool, workdir, on_progress,
                         current: dict) -> tuple[list[tuple[str, str]], str]:
    """Downloads the highest quality that works, stepping down one quality at a time.

    A quality counts as failed when ani-cli/yt-dlp fails or the file doesn't pass
    postprocess checks. Returns the finished files and the quality used.
    """
    item_id = item["id"]
    try:
        offered = await anicli.qualities(item["query"], index, item["episode"], dub)
    except anicli.AniCliError:
        offered = []  # ani-cli picks the best on its own
    order = anicli.quality_order(offered, item["wanted_quality"])
    errors = []
    for attempt, quality in enumerate(order):
        if _cancelled(item_id):
            raise asyncio.CancelledError()
        label = f"{quality}p" if quality.isdigit() else quality
        current["label"] = (("Dub " if dub else "Sub ") if item["mode"] == "both" else "") + label
        _set_item(item_id, progress=0, detail=f"Downloading {label}…" if not attempt
                  else f"{errors[-1]} Trying {label}…")
        shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True)
        try:
            _set_phase(item_id, "download")
            files = await anicli.download(
                item["query"], index, item["episode"], dub, quality, str(workdir), on_progress,
                on_start=lambda proc: _running.__setitem__(item_id, proc),
            )
            if _cancelled(item_id):
                raise asyncio.CancelledError()
            _set_phase(item_id, "finishing")
            _set_item(item_id, detail=f"Checking and remuxing {label}…", progress=100)
            outputs = await asyncio.to_thread(
                postprocess.finalize, files, str(workdir), f"{item['series_name']} S{item['season']:02d}E{item['episode']}",
                "dub" if dub else "sub")
            return outputs, label
        except (anicli.AniCliError, postprocess.BrokenDownload) as exc:
            if _cancelled(item_id):
                raise asyncio.CancelledError()
            errors.append(f"{label} failed ({exc}).")
            log.info("Episode %s of %s: %s", item["episode"], item["title"], errors[-1])
    raise anicli.AniCliError(" ".join(errors) or "No quality could be downloaded.")


async def _download_both(item, index: int, workdir, on_progress, current) -> tuple[list[tuple[str, str]], str, str]:
    """Sub and dub in one file with two audio tracks (Japanese and English).

    The sub comes first (its video, Japanese audio and subtitles are kept); the dub only
    contributes its English audio. If the dub can't be added, the episode is still saved
    with Japanese audio and the returned note says why.
    """
    item_id = item["id"]
    outputs, quality_used = await _download_best(item, index, False, workdir / "sub", on_progress, current)
    # Try the dub at the same quality first, so its download stays as small as the sub's
    wanted = dict(item)
    wanted["wanted_quality"] = quality_used.rstrip("p") if quality_used.rstrip("p").isdigit() else item["wanted_quality"]
    try:
        dub_index = await anicli.resolve_index(item["query"], item["result_index"], item["title"], True)
        dub_outputs, _ = await _download_best(wanted, dub_index, True, workdir / "dub", on_progress, current)
        sub_video = next(path for path, suffix in outputs if suffix == ".mp4")
        dub_video = next(path for path, suffix in dub_outputs if suffix == ".mp4")
        merged = str(workdir / "dual.mp4")
        _set_item(item_id, detail="Combining Japanese and English audio…")
        await asyncio.to_thread(postprocess.merge_dual_audio, sub_video, dub_video, merged,
                                db.get_setting("both_default"), f"{item['series_name']} S{item['season']:02d}E{item['episode']}")
        outputs = [(merged, ".mp4") if suffix == ".mp4" else (path, suffix) for path, suffix in outputs]
        return outputs, f"{quality_used} · sub+dub", ""
    except asyncio.CancelledError:
        raise
    except postprocess.SameAudio:
        note = "No English dub on the site yet (it served the Japanese audio again), so this has Japanese audio only."
    except (anicli.AniCliError, postprocess.BrokenDownload) as exc:
        note = f"Saved with Japanese audio only: the dub couldn't be added ({exc})."
    if _cancelled(item_id):
        raise asyncio.CancelledError()
    return outputs, f"{quality_used} · sub only", note


def _cancelled(item_id: int) -> bool:
    if item_id in _stopped:
        return True
    row = db.query_one("SELECT status FROM items WHERE id = ?", (item_id,))
    return row is None or row["status"] == "cancelled"


async def _run_item(item) -> None:
    item_id = item["id"]
    workdir = config.TMP_DIR / f"item-{item_id}"
    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True)
    _set_item(item_id, status="running", progress=0, detail="Finding stream…", error="")
    last_write = last_log = 0.0
    log_lines: list[str] = []
    current = {"label": ""}  # the quality being downloaded, shown before yt-dlp's progress

    def on_progress(percent, detail, line):
        nonlocal last_write, last_log
        got = autotune.parse_bytes(line)
        if got:
            autotune.feed(item_id, *got)
        log_lines.append(line)
        del log_lines[:-30]
        if time.monotonic() - last_write < 1 and percent != 100:
            return
        # The log is only read after the episode ends, so it's saved now and then, not every second
        fields = {"log": "\n".join(log_lines)} if time.monotonic() - last_log >= 10 else {}
        if fields:
            last_log = time.monotonic()
        last_write = time.monotonic()
        if percent is not None:
            fields["progress"] = percent
        if detail:
            fields["detail"] = f"{current['label']} · {detail}" if current["label"] else detail
        if fields:
            _set_item(item_id, **fields)

    try:
        location = locations.get(item["location_id"])
        await _share_ready(location)
        if (item["follow_id"] or db.get_setting("skip_existing")) and await asyncio.to_thread(
                existing_episodes, location["id"], item["series_name"], item["season"], item["title"],
                [item["episode"]], item["episode_offset"]):
            # Queued while the share was down, when nobody could tell
            _settle(item_id, status="skipped", progress=100, detail="Already downloaded")
            _after_done(item, "", location)
            return
        dub = item["mode"] == "dub"
        index = await anicli.resolve_index(item["query"], item["result_index"], item["title"], dub)
        note = ""
        if item["mode"] == "both":
            outputs, quality_used, note = await _download_both(item, index, workdir, on_progress, current)
        else:
            outputs, quality_used = await _download_best(item, index, dub, workdir, on_progress, current)
        await _wait_for_share(item_id, location)
        if _cancelled(item_id):
            raise asyncio.CancelledError()
        _set_item(item_id, detail="Moving to " + location["name"] + "…", progress=100)
        naming = db.get_setting("naming")
        target = episode_path(location["path"], item["series_name"], item["season"], item["episode"], item["title"],
                              naming, item["episode_offset"])
        video = await asyncio.to_thread(_move_into_place, outputs, str(target), location)
        await asyncio.to_thread(library.add_episode, video, location["name"])
        # Cancelled during the copy: too late, it's in the library, so say so
        _settle(item_id, status="done", detail=note, error="", dest=video, quality=quality_used, log="\n".join(log_lines),
                bytes=autotune.downloaded(item_id))
        _after_done(item, video, location)
    except _Waiting:
        _paused[item["location_id"]] = time.monotonic() + SHARE_WAIT
        if not _cancelled(item_id):
            _set_item(item_id, status="queued", detail=f"Waiting for {location['name']} to reconnect…")
    except asyncio.CancelledError:
        if not _cancelled(item_id):  # AniStash itself is stopping: carry on after the restart
            _set_item(item_id, status="queued", detail="")
            raise
        _settle(item_id, status="cancelled", detail="")
    except (anicli.AniCliError, locations.LocationError, OSError) as exc:
        if _cancelled(item_id):
            _settle(item_id, status="cancelled", detail="")
            return
        log.warning("Episode %s of %s failed: %s", item["episode"], item["title"], exc)
        if isinstance(exc, anicli.AniCliError) and autotune.THROTTLED.search(str(exc)) and auto():
            controller().failed()
        _set_item(item_id, status="failed", detail="", error=str(exc), log="\n".join(log_lines))
    except Exception as exc:  # keep the worker alive whatever happens
        log.exception("Unexpected error downloading item %s", item_id)
        _set_item(item_id, status="failed", detail="", error=f"Unexpected error: {exc}")
    finally:
        _running.pop(item_id, None)
        _stopped.discard(item_id)
        _phase.pop(item_id, None)
        autotune.finish(item_id)
        shutil.rmtree(workdir, ignore_errors=True)
        _wake.set()


def rescan(batch_id: int) -> int:
    """Asks the media server again to scan a batch's finished episodes. Returns the folder count."""
    row = db.query_one("SELECT location_id FROM batches WHERE id = ?", (batch_id,))
    if not row:
        raise QueueError("That download doesn't exist.")
    if not mediaserver.configured():
        raise QueueError("No media server is set up (Settings → Media server).")
    dests = [r["dest"] for r in db.query("SELECT dest FROM items WHERE batch_id = ? AND status = 'done' AND dest != ''",
                                         (batch_id,))]
    folders = sorted({os.path.dirname(d) for d in dests})
    if not folders:
        raise QueueError("Nothing in this download has finished yet.")
    db.execute("UPDATE batches SET warning = '' WHERE id = ?", (batch_id,))
    mediaserver.notify(folders, locations.get(row["location_id"]), batch_id)
    return len(folders)


def _after_done(item, video: str, location) -> None:
    """`video` is empty for an episode that turned out to be there already."""
    refresh = db.get_setting("media_refresh")
    if refresh == "off":
        return
    if refresh == "episode":
        if not video:
            return
        mediaserver.notify([os.path.dirname(video)], location, item["batch_id"])
        return
    remaining = db.query_one("SELECT COUNT(*) AS n FROM items WHERE batch_id = ? AND status IN ('queued', 'running')",
                             (item["batch_id"],))["n"]
    if remaining == 0:
        dests = [r["dest"] for r in db.query("SELECT dest FROM items WHERE batch_id = ? AND status = 'done' AND dest != ''",
                                             (item["batch_id"],))]
        folders = sorted({os.path.dirname(d) for d in dests})
        if folders:
            mediaserver.notify(folders, location, item["batch_id"])


async def worker() -> None:
    """Starts queued items, up to the configured number at once, or as many as Auto finds fastest."""
    db.execute("UPDATE items SET status = 'queued', detail = '' WHERE status = 'running'")
    last_tick = 0.0
    while True:
        try:
            ctl = controller()
            downloading = sum(1 for i in _running if _phase.get(i, "download") == "download")
            if time.monotonic() - last_tick >= TICK:
                last_tick = time.monotonic()
                # in fixed mode too, for the speed shown on Downloads
                ctl.observe(autotune.arrived(), {i: autotune.downloaded(i) for i in _running
                                                 if _phase.get(i, "download") == "download"})
                if auto():
                    ctl.tick(downloading, len(_queued(1)))
                    if ctl.n != db.get_setting("auto_best"):
                        db.set_settings(auto_best=ctl.n)  # where the next start begins
            if auto():
                # Only downloads use the line: an episode converting or copying doesn't hold a slot
                slots, cap = ctl.n, ctl.n + autotune.FINISHING_EXTRA
            else:
                slots = cap = max(1, min(int(db.get_setting("concurrency") or 1), 5))
            while downloading < slots and len(_running) < cap and db.get_setting("setup_complete"):
                item = _next_item()
                if not item:
                    break
                downloading += 1
                _phase[item["id"]] = "download"
                _running[item["id"]] = None
                db.execute("UPDATE items SET status = 'running' WHERE id = ?", (item["id"],))
                task = asyncio.create_task(_run_item(item))
                _tasks.add(task)
                task.add_done_callback(_tasks.discard)
        except Exception:
            log.exception("Queue worker error")
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), 5)
        except asyncio.TimeoutError:
            pass
