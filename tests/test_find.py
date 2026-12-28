"""Search with one result per show, and a show's episodes straight from its AniList page."""

from app import anicli, anilist, db, find
from tests.test_titles import _site


def media(id, english, romaji=None, format="TV", year=2020, popularity=1000, relations=()):
    return {"id": id, "title": {"english": english, "romaji": romaji or english}, "format": format, "seasonYear": year,
            "popularity": popularity, "relations": {"edges": [
                {"relationType": kind, "node": {"id": other, "type": "ANIME"}} for kind, other in relations]}}


def test_seasons_movies_and_specials_are_one_result():
    shows = find.group([
        media(3, "Curse: The Culling", year=2026, relations=[("PREQUEL", 2)]),
        media(9, "Curse PV", format="ONA", year=None),
        media(8, "Curse Theme", format="MUSIC"),
        media(1, "Curse", year=2020, popularity=9000),
        media(4, "Curse 0", format="MOVIE", year=2021, relations=[("SEQUEL", 1)]),
        media(7, "Cursed Kitchen", year=2019),
        # 2 isn't among the results, but it connects 1 and 3
        media(5, "Another Name", format="OVA", year=2023, relations=[("PARENT", 1), ("SEQUEL", 2)])])
    assert [(s["id"], s["title"], s["seasons"], s["movies"], s["years"]) for s in shows] == [
        (1, "Curse", 2, 1, [2020, 2026]), (7, "Cursed Kitchen", 1, 0, [2019, 2019])]


def test_a_promo_before_the_show_isnt_its_first_season():
    show, = find.group([media(1, "Show", year=2020, popularity=50000, relations=[("PREQUEL", 2)]),
                        media(2, "Show Short", format="ONA", year=2018, popularity=300)])
    assert show["id"] == 1 and show["seasons"] == 1


def test_find_answers_while_typing_without_the_site(isolated, monkeypatch):
    c = _site(isolated)

    async def search(query):
        return [media(1, "Blue Box"), media(2, "Blue Box Season 2", year=2026)]

    async def never(*args, **kwargs):
        raise AssertionError("the download site was asked")
    monkeypatch.setattr(anilist, "search", search)
    monkeypatch.setattr(anicli, "search", never)
    assert [s["title"] for s in c.get("/api/find", params={"q": "blue"}).json()["shows"]] == ["Blue Box"]
    assert c.get("/api/find", params={"q": "b"}).json()["shows"] == []

    async def down(query):
        raise RuntimeError("AniList unreachable")
    monkeypatch.setattr(anilist, "search", down)
    assert c.get("/api/find", params={"q": "blue"}).json() == {"shows": []}  # the page asks the site instead


def test_the_site_finds_shows_anilist_doesnt_know(isolated, monkeypatch):
    c = _site(isolated)

    async def search(query, dub=False, fresh=False):
        return [anicli.Result(1, "Known: Specials"), anicli.Result(2, "Known"), anicli.Result(3, "Known Season 2"), anicli.Result(4, "Homemade")]

    async def best_match(title):
        return media(7, "Known") if title == "Known" else None
    monkeypatch.setattr(anicli, "search", search)
    monkeypatch.setattr(anilist, "best_match", best_match)
    shows = c.get("/api/find", params={"q": "kno", "site": True}).json()["shows"]
    assert [(s["id"], s["title"], s["site"]["index"]) for s in shows] == [(7, "Known", 2), (None, "Homemade", 4)]


def test_picks_the_right_entry_on_the_site():
    results = [anicli.Result(1, "Curse (TV)"), anicli.Result(2, "Curse 2nd Season"), anicli.Result(3, "Curse 0 Movie"),
               anicli.Result(4, "Curse: Specials")]
    assert find.pick(["Curse"], results).index == 1
    assert find.pick(["Curse Season 2"], results).index == 2
    assert find.pick(["Curse 0"], results).index == 3
    assert find.pick(["Something Else"], results) is None


def _details(monkeypatch, english, romaji, names=()):
    async def details(media_id):
        return {"english": english, "romaji": romaji, "names": list(names)} if media_id == 5 else None
    monkeypatch.setattr(anilist, "details", details)


def test_episodes_for_an_anime_page(isolated, monkeypatch):
    c = _site(isolated)
    _details(monkeypatch, "Show Season 2", "Sho 2")
    data = c.get("/api/anime/5/episodes").json()
    assert data["match"] == "Show Season 2" and data["series_name"].startswith("Show")
    assert {s["title"] for s in data["seasons"]} >= {"Show", "Show Season 2"}
    assert c.get("/api/anime/6/episodes").status_code >= 400


def test_an_uncertain_match_asks_instead_of_guessing(isolated, monkeypatch):
    c = _site(isolated)
    _details(monkeypatch, "Completely Different", "Zenzen Chigau")
    data = c.get("/api/anime/5/episodes").json()
    assert data["match"] is None and "Show" in [x["title"] for x in data["choices"]]
    _details(monkeypatch, "nothing", "nothing")
    assert c.get("/api/anime/5/episodes").json() == {"match": None, "choices": []}


async def _lookup(monkeypatch, title, known):
    async def best(name):
        return known.get(name)
    monkeypatch.setattr(anilist, "_best_match", best)
    return await anilist.lookup(title)


def test_specials_get_the_shows_artwork_but_not_its_facts(monkeypatch):
    import asyncio
    show = {**media(1, "Curse"), "coverImage": {"large": "https://x/c.jpg"}, "episodes": 24, "averageScore": 84}
    found = asyncio.run(_lookup(monkeypatch, "Curse: Specials", {"Curse": show}))
    assert found["cover"] == "https://x/c.jpg" and found["episodes"] is None and found["score"] is None
    assert asyncio.run(_lookup(monkeypatch, "Other: Specials", {"Curse": show})) is None


def test_the_week_keeps_japanese_series(isolated, monkeypatch):
    c = _site(isolated)
    slots = [{"airingAt": 100 + i, "episode": i, "media": {**media(i, f"Show {i}", format=f), "countryOfOrigin": country, "isAdult": adult}}
             for i, (f, country, adult) in enumerate([("TV", "JP", False), ("MOVIE", "JP", False), ("TV", "CN", False), ("TV", "JP", True), ("ONA", "JP", False)])]
    pages = []

    async def gql(query, variables, key, ttl):
        pages.append(variables["page"])
        return {"Page": {"pageInfo": {"hasNextPage": variables["page"] < 2}, "airingSchedules": slots if variables["page"] == 1 else [{"airingAt": 1, "episode": 1, "media": None}]}}
    monkeypatch.setattr(anilist, "_gql", gql)
    items = c.get("/api/browse/week").json()["items"]
    assert [(m["id"], m["at"], m["episode"]) for m in items] == [(0, 100, 0), (4, 104, 4)] and pages == [1, 2]
    assert c.get("/api/browse/nope").status_code == 404


def test_follows_say_which_anime_they_are(isolated):
    """The guide on Browse highlights followed shows by their AniList id."""
    c = _site(isolated)
    db.execute("INSERT INTO follows (series_name, season, query, result_index, title, mode, quality, location_id, anilist_id, created_at) "
               "VALUES ('Curse', 1, 'curse', 1, 'Curse', 'sub', 'best', 1, 235, 0)")
    assert [f["anilist_id"] for f in c.get("/api/follows").json()["follows"]] == [235]
