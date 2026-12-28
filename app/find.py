"""Finding a show: one result per show, however many seasons, movies and specials it has.

AniList (fast, with artwork) answers while you type. Its separate entries for each season are put
back together into one show. The download site is only asked when AniList doesn't know the name, or
when a show's page needs its episodes.
"""

import asyncio
import logging
import re

from . import anicli, anilist, shows
from .naming import base_title, detect_part, detect_season, is_special, normalize

log = logging.getLogger("anistash.find")

SAME_STORY = {"PREQUEL", "SEQUEL", "PARENT", "SIDE_STORY", "SUMMARY", "ALTERNATIVE"}
PROMO = re.compile(r"\b(pvs?|promo|cm|teaser|trailer)\b", re.IGNORECASE)


def group(media: list[dict]) -> list[dict]:
    """Search results put together into shows, in the order AniList ranked them."""
    # Music videos and trailers aren't something to look for (unless that's all there is)
    media = [m for m in media if m.get("format") != "MUSIC" and not PROMO.search(m["title"]["romaji"])] or media
    owner = {m["id"]: m["id"] for m in media}

    def find(x: int) -> int:
        while owner[x] != x:
            x = owner[x]
        return x

    def join(a: int, b: int) -> None:
        owner.setdefault(a, a)
        owner.setdefault(b, b)
        owner[find(b)] = find(a)

    by_name: dict[str, int] = {}
    for m in media:
        for edge in (m.get("relations") or {}).get("edges") or []:
            # Through an entry that isn't in the results too: season 1 and 3 share season 2
            if edge["relationType"] in SAME_STORY and edge["node"].get("type") == "ANIME":
                join(m["id"], edge["node"]["id"])
        for name in (m["title"].get("english"), m["title"].get("romaji")):
            key = normalize(base_title(name or ""))
            if key:
                join(by_name.setdefault(key, m["id"]), m["id"])

    groups: dict[int, list[dict]] = {}
    for m in media:
        groups.setdefault(find(m["id"]), []).append(m)
    return [_show(entries) for entries in groups.values()]


def _show(entries: list[dict]) -> dict:
    seasons = [m for m in entries if m.get("format") in anilist.SEASON_FORMATS]
    order = lambda m: (m.get("seasonYear") or 9999, -(m.get("popularity") or 0))  # noqa: E731
    # The show is known by its first season. A short promo from before it isn't one
    known = max((m.get("popularity") or 0 for m in seasons), default=0)
    real = [m for m in seasons if (m.get("popularity") or 0) * 20 >= known]
    main = min(real, key=order) if real else max(entries, key=lambda m: m.get("popularity") or 0)
    years = [m["seasonYear"] for m in entries if m.get("seasonYear")]
    return {**anilist._card(main), "seasons": len(real),
            "about": re.sub(r"<[^>]+>|\s*\n\s*", " ", main.get("description") or "").strip()[:400],
            "movies": sum(1 for m in entries if m.get("format") == "MOVIE"),
            "years": [min(years), max(years)] if years else [],
            "names": sorted({n for m in entries for n in (m["title"].get("english"), m["title"].get("romaji")) if n})}


async def shows_named(query: str) -> list[dict]:
    query = " ".join(query.split())[:100]
    if len(query) < 2:
        return []
    return group(await anilist.search(query))


def _is_extra(title: str) -> bool:
    return is_special(title) or anilist.show_name(title) != anilist.plain_title(title)


async def on_site(query: str, dub: bool = False) -> list[dict]:
    """The same, from the download site: slower, but it also finds half-typed names and shows AniList
    doesn't have. Those come without an id, and with where to find them instead."""
    results = await anicli.search(query, dub)
    first: dict[str, anicli.Result] = {}
    for r in results:
        key = normalize(base_title(anilist.show_name(r.title))) or r.title
        if key not in first or (_is_extra(first[key].title) and not _is_extra(r.title)):
            first[key] = r

    async def card(r):
        try:
            media = await anilist.best_match(base_title(anilist.show_name(r.title)))
        except Exception:
            media = None
        site = {"query": query, "index": r.index, "title": r.title}
        return {**_show([media]), "site": site} if media else {"id": None, "title": r.title, "site": site}

    found, seen = [], set()
    for item in await asyncio.gather(*(card(r) for r in list(first.values())[:12])):
        if item["id"] is None or item["id"] not in seen:
            seen.add(item["id"])
            found.append(item)
    return found


def pick(names: list[str], results: list[anicli.Result]) -> anicli.Result | None:
    """The site's entry for an AniList entry: the same name, else the same season of the same show."""
    wanted = {normalize(n) for n in names}
    for r in results:
        if {normalize(r.title), normalize(anilist.plain_title(r.title))} & wanted:
            return r
    keys = {(normalize(base_title(n)), detect_season(n), detect_part(n), is_special(n)) for n in names}
    for r in results:
        if (normalize(base_title(r.title)), detect_season(r.title), detect_part(r.title), is_special(r.title)) in keys:
            return r
    return None


async def episodes_of(media_id: int, dub: bool) -> dict:
    """A show's seasons and episodes, straight from its AniList entry. When the site's entry for it
    can't be told for sure, `choices` has the candidates instead."""
    media = await anilist.details(media_id)
    if not media:
        raise anicli.AniCliError("AniList doesn't know this show.")
    names = [n for n in dict.fromkeys([media["english"], media["romaji"], *media["names"]]) if n]
    queries = list(dict.fromkeys(n for n in (media["english"], media["romaji"]) if n))
    # The full name of a later season often finds nothing, the show's own name does
    queries += [q for q in dict.fromkeys(base_title(n) for n in queries) if q not in queries]
    choices, errors = [], []
    for query in queries[:4]:
        try:
            results = [r for r in await anicli.search(query, dub) if r.title_known or normalize(query) in map(normalize, names)]
        except anicli.AniCliError as exc:
            errors.append(exc)
            continue
        match = pick(names, results)
        if match:
            data = await shows.seasons(query, match.index, match.title, dub)
            return {**data, "match": match.title}
        choices += [{"query": query, "index": r.index, "title": r.title} for r in results
                    if r.title not in {c["title"] for c in choices}]
    if not choices and len(errors) == len(queries[:4]) and not any("No results" in str(e) for e in errors):
        raise errors[0]
    return {"match": None, "choices": choices[:12]}
