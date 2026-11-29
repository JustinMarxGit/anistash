"""Auto mode for "downloads at once": measure what arrives, and run as many as fill the line.

Each episode already downloads in 16 pieces at once (ani-cli runs yt-dlp -N 16), and the
anime site's servers limit how fast one episode goes. So the controller learns two speeds
from what actually arrives: how fast one episode can go, and how fast the whole line can go.
It keeps enough episodes transferring to fill the line, plus one spare: one too many costs
little (they share the line), one too few leaves it idle. Episodes that are still finding
their stream don't transfer anything, so it starts more to cover for them, and it backs off
when the site starts refusing.

Pure logic with an injectable clock; app/jobs.py feeds it and asks it how many to run.
"""

import math
import re
import statistics
import time
from collections import deque

MAX_AUTO = 8
FINISHING_EXTRA = 2    # episodes converting or copying, on top of the ones downloading
DEFAULT_EPISODE = 350 * 1024 * 1024

_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4,
          "kB": 1000, "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4}
_YTDLP = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?\s*(\d+(?:\.\d+)?)\s*([KMGT]?i?B)\b")
_FFMPEG = re.compile(r"\bsize=\s*(\d+(?:\.\d+)?)\s*([kKMGT]?i?B)\b")


def parse_bytes(line: str) -> tuple[int, int] | None:
    """(bytes done, total bytes or 0) from a yt-dlp or ffmpeg progress line."""
    match = _YTDLP.search(line)
    if match and match.group(3) in _UNITS:
        size = float(match.group(2)) * _UNITS[match.group(3)]
        return int(size * float(match.group(1)) / 100), int(size)
    match = _FFMPEG.search(line)
    if match and match.group(2) in _UNITS:
        return int(float(match.group(1)) * _UNITS[match.group(2)]), 0
    return None


# What has arrived ---------------------------------------------------------------------

_meters: dict[int, dict] = {}
_arrived = 0  # bytes downloaded since start, by everything


def feed(item_id: int, done: int, size: int = 0) -> None:
    global _arrived
    m = _meters.setdefault(item_id, {"last": 0, "sum": 0, "size": 0})
    if done < m["last"]:
        m["last"] = 0  # a new file: a lower quality after a failure, or the dub after the sub
    _arrived += done - m["last"]
    m["sum"] += done - m["last"]
    m["last"] = done
    if size:
        m["size"] = size


def downloaded(item_id: int) -> int:
    return _meters.get(item_id, {}).get("sum", 0)


def finish(item_id: int) -> int:
    """Forgets an episode's meter and returns how much it downloaded."""
    return _meters.pop(item_id, {}).get("sum", 0)


def arrived() -> int:
    return _arrived


# How many at once ---------------------------------------------------------------------

MEMORY = 600     # seconds the fastest speeds seen are remembered (so a busier line is noticed)
SHARED = 0.75    # episodes slower than this share of their best are sharing a full line
GROW_EVERY = 10  # seconds between adding one more
PROBE_FOR = 25   # seconds after adding one before checking it helped
GAIN = 1.08      # ...by at least 8%
SHRINK_EVERY = 30


class Controller:
    def __init__(self, start: int = 3, clock=time.monotonic):
        self.clock = clock
        self.n = max(1, min(int(start), MAX_AUTO))
        self.ceiling = MAX_AUTO
        self.samples: deque[tuple[float, int]] = deque()
        self.items: dict[int, deque] = {}
        self.line: deque[tuple[float, float]] = deque()      # (time, total speed)
        self.episode: deque[tuple[float, float]] = deque()   # (time, fastest single episode)
        self.one = 0.0   # how fast a single episode can go
        self.duty = 1.0  # share of downloading episodes that are transferring (not finding a stream)
        self.changed = -1e9
        self.blocked_until = -1e9
        self.probe: tuple[float, float, int] | None = None  # (when, line speed before, n before) after adding one
        self.full: int | None = None  # transferring at once that already fill the line, when found
        self.full_until = -1e9

    # speed

    def observe(self, total: int, per_item: dict[int, int] | None = None) -> None:
        """total: bytes arrived so far, by everything. per_item: the same for each downloading episode."""
        now = self.clock()
        self.samples.append((now, total))
        while self.samples and self.samples[0][0] < now - 120:
            self.samples.popleft()
        for item_id, done in (per_item or {}).items():
            self.items.setdefault(item_id, deque(maxlen=6)).append((now, done))
        for item_id in list(self.items):
            if per_item is not None and item_id not in per_item:
                del self.items[item_id]

    def speed(self, window: float = 20) -> float:
        """Bytes per second over the last `window` seconds."""
        return _rate(self.samples, self.clock() - window)

    def _remember(self, series: deque, value: float) -> float:
        now = self.clock()
        series.append((now, value))
        while series and series[0][0] < now - MEMORY:
            series.popleft()
        return max(v for _, v in series)

    def tick(self, downloading: int, waiting: int) -> int:
        """Called every few seconds with how many episodes are downloading (or finding their stream)
        and how many could start. Returns how many should download at once."""
        now = self.clock()
        if now >= self.blocked_until:
            self.ceiling = MAX_AUTO  # the site's limit may have lifted
        speeds = [_rate(s, now - 15) for s in self.items.values()]
        moving = [v for v in speeds if v > 0]
        # Episodes started in the last 15 s haven't had time to show anything yet: leave them out,
        # or each new one would look like one more still finding its stream, and ask for another
        settled = [_rate(s, now - 15) > 0 for s in self.items.values() if now - s[0][0] >= 15]
        if settled:
            self.duty = 0.9 * self.duty + 0.1 * max(sum(settled) / len(settled), 0.3)
        if not moving:
            return self.n
        now_speed = self.speed(15)
        line = self._remember(self.line, now_speed)
        # How fast one episode can go is only seen while they aren't sharing a full line; learning it
        # then would make the line look emptier than it is
        middle = sorted(moving)[len(moving) // 2]
        if not self.one or middle >= self.one * SHARED or max(moving) > self.one:
            self.one = self._remember(self.episode, max(moving))
        one = self.one
        if self.probe and now - self.probe[0] >= PROBE_FOR:
            # Did one more make it faster? If not, the line was already full
            if line < self.probe[1] * GAIN:
                self.full, self.full_until = self.probe[2], now + MEMORY
            self.probe = None
        if now >= self.full_until:
            self.full = None  # look again now and then: the line may be freer
        # Sharing a full line: each slower than one on its own, and the total near the most seen.
        # (Slow episodes on a line that isn't full mean the site got slower: more will help.)
        shared = (middle < one * SHARED and now_speed >= line * 0.85) or (self.full is not None and len(moving) >= self.full)
        if not shared:
            # Every episode runs as fast as one can on its own: the line has room for more
            want = self.n + 1 if waiting and downloading >= self.n and not self.probe else self.n
        else:
            # Enough to fill the line, plus a spare, more if some are still finding their stream
            fill = math.ceil(line / one) + 1
            if self.full is not None:
                fill = min(fill, self.full + 1)
            want = math.ceil(fill / self.duty)
        want = max(1, min(want, self.ceiling, MAX_AUTO))
        if want > self.n and now - self.changed >= GROW_EVERY and now >= self.blocked_until:
            if not shared:
                self.probe = (now, line, len(moving))
            self.n, self.changed = self.n + 1, now
        elif want < self.n and now - self.changed >= SHRINK_EVERY:
            self.n, self.changed = self.n - 1, now
        return self.n

    def failed(self) -> None:
        """An episode failed in a way that smells of throttling: one fewer, and no more than that
        for a while."""
        now = self.clock()
        self.n = max(1, self.n - 1)
        self.ceiling = self.n
        self.changed, self.blocked_until = now, now + 600


def _rate(samples, since: float) -> float:
    if len(samples) < 2:
        return 0.0
    now, total = samples[-1]
    old = next(((t, b) for t, b in samples if t >= since), samples[0])
    return (total - old[1]) / (now - old[0]) if now > old[0] else 0.0


THROTTLED = re.compile(r"\b(403|429)\b|forbidden|too many requests|timed? ?out|fragment|connection|reset by peer",
                       re.IGNORECASE)


# Which first --------------------------------------------------------------------------

def unit(row) -> float:
    """Bytes per download (Sub + Dub is two)."""
    return row["bytes"] / (2 if row["mode"] == "both" else 1)


def estimates(queued: list, finished: list) -> dict[int, float]:
    """Expected bytes for each queued item (rows with id, batch_id, mode), learned from finished
    items (rows with batch_id, mode, bytes): the same show-season first, then everything."""
    by_batch: dict[int, list[float]] = {}
    for row in finished:
        by_batch.setdefault(row["batch_id"], []).append(unit(row))
    overall = statistics.median([u for us in by_batch.values() for u in us]) if by_batch else DEFAULT_EPISODE
    out = {}
    for row in queued:
        learned = by_batch.get(row["batch_id"])
        size = statistics.median(learned) if learned else overall
        out[row["id"]] = size * (2 if row["mode"] == "both" else 1)
    return out


def biggest_first(queued: list, sizes: dict[int, float]):
    """The item to start so everything finishes soonest: the biggest job first, so the queue
    doesn't end with one long episode downloading on its own. Ties keep queue order."""
    if not queued:
        return None
    return max(enumerate(queued), key=lambda pair: (sizes.get(pair[1]["id"], 0), -pair[0]))[1]
