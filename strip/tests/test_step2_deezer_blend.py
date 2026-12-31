"""Step two: Deezer, results from both services blended into one list, and the typing gate."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from cadence_strip import ranking
from cadence_strip.app import create_app
from cadence_strip.typing_gate import TypingGate
from tests.test_step1_apple import KEY, album as apple_album, cfg_header, song as apple_song

WEEKND = {"id": 4050205, "name": "The Weeknd", "picture_xl": "https://cdn-images.dzcdn.net/images/artist/581693b4724a7fcfa754455101e13a44/1000x1000-000000-80-0-0.jpg", "type": "artist"}
AFTER_HOURS = {"id": 137217782, "title": "After Hours", "md5_image": "fd00ebd6d30d7253f813dba3bb1c66a9", "release_date": "2020-03-20", "type": "album"}


def dz_track(track_id: int, title: str, rank: int, artist: dict | None = None, album: dict | None = None, **extra) -> dict:
    return {"id": track_id, "title": title, "duration": 200, "rank": rank, "artist": artist or WEEKND, "album": album or AFTER_HOURS, "type": "track", **extra}


@pytest.fixture
async def client():
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            yield c


def mock_deezer(tracks=(), albums=(), artists=()):
    respx.get("https://api.deezer.com/search").respond(json={"data": list(tracks)})
    respx.get("https://api.deezer.com/search/album").respond(json={"data": list(albums)})
    respx.get("https://api.deezer.com/search/artist").respond(json={"data": list(artists)})


def mock_apple(rows=(), artists=()):
    respx.get("https://itunes.apple.com/search", params={"entity": "song,album"}).respond(json={"results": list(rows)})
    respx.get("https://itunes.apple.com/search", params={"entity": "musicArtist"}).respond(json={"results": list(artists)})


@respx.mock
async def test_popularity_puts_the_original_above_covers_and_one_copy_is_kept(client):
    cover_artist = {"id": 1, "name": "Teddy Swims", "type": "artist"}
    mock_deezer(
        tracks=[dz_track(10, "Blinding Lights", 300_000, artist=cover_artist), dz_track(11, "Blinding Lights", 984_833)],
        artists=[WEEKND | {"nb_fan": 14_913_375}],
    )
    mock_apple(rows=[apple_song(1, "Blinding Lights", artist="Teddy Swims"), apple_song(2, "Blinding Lights", artist="The Weeknd"), apple_song(3, "Only On Apple", artist="The Weeknd")])
    body = (await client.get("/catalog/search", params={"q": "blinding lights"})).json()
    first = body["tracks"][0]
    assert (first["artist"], first["id"]) == ("The Weeknd", "gw_ext_dz_11")  # Deezer's copy, not Apple's.
    assert [t["artist"] for t in body["tracks"]].count("The Weeknd") == 2  # Plus the Apple-only song.
    assert sum(1 for t in body["tracks"] if t["title"] == "Blinding Lights") == 2
    assert any(t["id"] == "gw_ext_it_3" for t in body["tracks"])


@respx.mock
async def test_apple_alone_still_answers_when_deezer_is_busy(client):
    respx.get(url__startswith="https://api.deezer.com/").respond(json={"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}})
    mock_apple(rows=[apple_song(2, "Blinding Lights", artist="The Weeknd")])
    res = await client.get("/catalog/search", params={"q": "blinding lights"})
    assert res.status_code == 200
    assert [t["id"] for t in res.json()["tracks"]] == ["gw_ext_it_2"]
    manifest = (await client.get("/manifest.json")).json()
    assert {m["id"]: m["status"] for m in manifest["modules"]}["deezer"] == "error"


@respx.mock
async def test_both_services_down_is_reported(client):
    respx.get(url__startswith="https://api.deezer.com/").mock(side_effect=httpx.ConnectError("down"))
    respx.get(url__startswith="https://itunes.apple.com/").mock(side_effect=httpx.ConnectError("down"))
    res = await client.get("/catalog/search", params={"q": "anything"}, headers={"X-Cadence-Config": cfg_header(disabledModules=["youtube"])})
    assert res.status_code == 502
    with_youtube = await client.get("/catalog/search", params={"q": "anything else"})
    assert [a["id"][:8] for a in with_youtube.json()["albums"]] == ["gw_yt_q_"]  # YouTube may still have it.


@respx.mock
async def test_switching_deezer_off_leaves_only_apple(client):
    mock_apple(rows=[apple_song(2, "Blinding Lights", artist="The Weeknd")])
    deezer = respx.get(url__startswith="https://api.deezer.com/").respond(json={"data": []})
    res = await client.get("/catalog/search", params={"q": "blinding lights"}, headers={"X-Cadence-Config": cfg_header(disabledModules=["deezer"])})
    assert res.json()["tracks"][0]["id"] == "gw_ext_it_2"
    assert not deezer.called


@respx.mock
async def test_one_artist_on_both_services_is_listed_once_with_the_deezer_photo(client):
    mock_deezer(tracks=[dz_track(11, "Blinding Lights", 984_833)], artists=[WEEKND | {"nb_fan": 14_913_375}])
    mock_apple(rows=[apple_song(2, "Blinding Lights", artist="The Weeknd") | {"artistId": 479756766}])
    body = (await client.get("/catalog/search", params={"q": "the weeknd"})).json()
    assert [a["id"] for a in body["artists"]] == ["gw_ext_ar_4050205"]


@respx.mock
async def test_same_album_on_both_services_is_listed_once(client):
    mock_deezer(albums=[AFTER_HOURS | {"artist": WEEKND, "record_type": "album", "nb_tracks": 14}])
    mock_apple(rows=[apple_album(1499378108, "After Hours") | {"artistName": "The Weeknd"}])
    body = (await client.get("/catalog/search", params={"q": "after hours", "type": "album"})).json()
    assert [a["id"] for a in body["albums"] if not a["id"].startswith("gw_yt_q_")] == ["gw_ext_al_137217782"]


# -- Deezer items ----------------------------------------------------------------------------------------------------


@respx.mock
async def test_deezer_album_has_every_song_across_pages(client):
    respx.get("https://api.deezer.com/album/137217782").respond(json=AFTER_HOURS | {"artist": WEEKND, "record_type": "album", "nb_tracks": 101, "genres": {"data": [{"name": "R&B"}]}})
    page1 = [dz_track(1000 + i, f"Song {i}", 1, track_position=i + 1, disk_number=1) for i in range(100)]
    page2 = [dz_track(2000, "Bonus", 1, track_position=1, disk_number=2)]
    respx.get("https://api.deezer.com/album/137217782/tracks", params={"index": "0"}).respond(json={"data": page1, "next": "x"})
    respx.get("https://api.deezer.com/album/137217782/tracks", params={"index": "100"}).respond(json={"data": page2})
    body = (await client.get("/catalog/items/gw_ext_al_137217782")).json()
    assert body["songCount"] == 101 and body["genre"] == "R&B" and body["year"] == 2020
    assert body["tracks"][-1]["title"] == "Bonus" and body["tracks"][-1]["discNumber"] == 2
    assert all(t["albumId"] == "gw_ext_al_137217782" for t in body["tracks"])


@respx.mock
async def test_deezer_artist_has_discography_newest_first(client):
    respx.get("https://api.deezer.com/artist/4050205").respond(json=WEEKND | {"nb_album": 3})
    respx.get("https://api.deezer.com/artist/4050205/albums").respond(json={"data": [
        {"id": 1, "title": "After Hours", "record_type": "album", "release_date": "2020-03-20", "type": "album"},
        {"id": 2, "title": "Hurry Up Tomorrow", "record_type": "album", "release_date": "2025-01-31", "type": "album"},
        {"id": 3, "title": "Dancing In The Flames", "record_type": "single", "release_date": "2024-09-13", "type": "album"},
    ]})
    body = (await client.get("/catalog/items/gw_ext_ar_4050205")).json()
    assert [a["title"] for a in body["albums"]] == ["Hurry Up Tomorrow", "Dancing In The Flames", "After Hours"]
    assert body["albums"][1]["releaseTypes"] == ["Single"]
    assert all(a["artist"] == "The Weeknd" for a in body["albums"])


@respx.mock
async def test_deezer_artist_photo_at_the_size_asked_for(client):
    respx.get("https://api.deezer.com/artist/4050205").respond(json=WEEKND)
    photo = respx.get("https://cdn-images.dzcdn.net/images/artist/581693b4724a7fcfa754455101e13a44/500x500-000000-80-0-0.jpg").respond(content=b"img", headers={"Content-Type": "image/jpeg"})
    res = await client.get("/cover/gw_ext_ar_4050205", params={"size": 500})
    assert res.status_code == 200 and photo.called


@respx.mock
async def test_deezer_album_switched_off_is_not_served(client):
    res = await client.get("/catalog/items/gw_ext_al_1", headers={"X-Cadence-Config": cfg_header(disabledModules=["deezer"])})
    assert res.status_code == 404


# -- typing gate -----------------------------------------------------------------------------------------------------


async def test_a_word_typed_quickly_drops_the_searches_in_between():
    gate = TypingGate(hold=0.2)
    first = await gate.admit("kend")  # The first of a run goes at once.
    middle = asyncio.create_task(gate.admit("kendr"))
    await asyncio.sleep(0.05)
    last = asyncio.create_task(gate.admit("kendri"))
    assert first is True
    assert await middle is False
    assert await last is True


async def test_unrelated_searches_and_short_ones():
    gate = TypingGate(hold=0.2)
    assert await gate.admit("a") is False
    assert await gate.admit("drake") is True
    assert await gate.admit("hozier") is True  # Not typing on from "drake": the server completing an album.


async def test_a_tapped_suggestion_goes_at_once():
    gate = TypingGate(hold=5)
    await gate.admit("tay")
    gate.suggested(["taylor swift"])
    assert await asyncio.wait_for(gate.admit("taylor swift"), timeout=1) is True


def test_song_key_ignores_featured_artists():
    a = {"title": "luther (with SZA)", "artist": "Kendrick Lamar & SZA"}
    b = {"title": "luther", "artist": "Kendrick Lamar"}
    assert ranking.song_key(a) == ranking.song_key(b)


def test_songs_and_albums_borrowing_an_artists_name_go_down():
    parts = [{
        "tracks": [
            {"id": "a", "title": "coldplay yellow", "artist": "Serene Soundscapes"},
            {"id": "b", "title": "Yellow (Coldplay) [Fingerstyle]", "artist": "Daniel Padim"},
            {"id": "c", "title": "Yellow", "artist": "Coldplay", "album": "Parachutes"},
        ],
        "albums": [
            {"id": "x", "title": "Humble (Homage to Kendrick Lamar)", "artist": "Someone"},
            {"id": "y", "title": "Parachutes", "artist": "Coldplay"},
        ],
        "artists": [],
    }]
    out = ranking.blend("coldplay yellow", parts)
    assert [t["id"] for t in out["tracks"]][0] == "c"
    assert out["albums"][0]["id"] == "y"  # The album of the top song.


def test_discography_keeps_the_plain_single_over_its_remix():
    albums = [
        {"id": "1", "title": "Timeless (Remix)", "artist": "The Weeknd", "releaseTypes": ["Single"]},
        {"id": "2", "title": "Timeless", "artist": "The Weeknd", "releaseTypes": ["Single"]},
        {"id": "3", "title": "Timeless", "artist": "The Weeknd", "releaseTypes": ["Album"]},
    ]
    assert [a["id"] for a in ranking.dedupe(albums, "album")] == ["2", "3"]


@respx.mock
async def test_nearly_empty_deezer_artist_is_filled_from_apple(client):
    respx.get("https://api.deezer.com/artist/290619").respond(json={"id": 290619, "name": "Pritam", "type": "artist"})
    respx.get("https://api.deezer.com/artist/290619/albums").respond(json={"data": [], "total": 0})
    respx.get("https://itunes.apple.com/search", params={"attribute": "artistTerm"}).respond(
        json={"results": [{"wrapperType": "artist", "artistName": "Pritam", "artistId": 7}]}
    )
    respx.get("https://itunes.apple.com/lookup").respond(json={"results": [
        {"wrapperType": "artist", "artistName": "Pritam", "artistId": 7},
        apple_album(55, "Yeh Jawaani Hai Deewani") | {"artistName": "Pritam", "artistId": 7},
    ]})
    body = (await client.get("/catalog/items/gw_ext_ar_290619")).json()
    assert [a["id"] for a in body["albums"]] == ["gw_ext_it_al_55"]
    assert body["id"] == "gw_ext_ar_290619"


def test_long_discography_drops_uploads_nobody_follows_but_keeps_new_releases():
    from cadence_strip.sources.deezer import trim_discography

    real = [{"id": f"r{i}", "_fans": 5000 + i, "_released": "2020-01-01"} for i in range(10)]
    junk = [{"id": f"j{i}", "_fans": 3, "_released": "2024-01-01"} for i in range(40)]
    new = [{"id": "new", "title": "Ek Din", "_fans": 0, "_released": "2026-12-29"}]
    new_mix = [{"id": "mix", "title": "New Year Party Non-Stop Mashup", "_fans": 3, "_released": "2026-12-29"}]
    kept = trim_discography(real + junk + new + new_mix, today="2026-12-01")
    assert {a["id"] for a in kept} == {a["id"] for a in real} | {"new"}
    assert trim_discography(junk[:5]) == junk[:5]  # Short lists are left alone.


async def test_background_work_leaves_slots_for_people():
    from cadence_strip.sources.deezer import Pacer

    pacer = Pacer(limit=4, window=0.3)
    assert await pacer.turn(0, spare=2) and await pacer.turn(0, spare=2)
    assert not await pacer.turn(0, spare=2)  # Background work stops at its share...
    assert await pacer.turn(0) and await pacer.turn(0)  # ...and people still get theirs at once.
    assert not await pacer.turn(0)
    assert await pacer.turn(1.0, spare=2)  # Waiting for room works too.


def test_a_song_named_like_another_artist_is_not_a_knockoff():
    from cadence_strip.ranking import blend

    real = {"id": "gw_ext_dz_1", "title": "Believer", "artist": "Imagine Dragons", "album": "Evolve", "_rank": 946141}
    other = {"id": "gw_ext_it_2", "title": "Demons", "artist": "Imagine Dragons", "album": "Night Visions"}
    odd = {"id": "gw_ext_it_3", "title": "Imagine Dragons", "artist": "Believer", "album": "Imagine Dragons"}
    homage = {"id": "gw_ext_it_4", "title": "Believer (Tribute to Imagine Dragons)", "artist": "Piano Guys", "album": "x"}
    got = [t["id"] for t in blend("believer imagine dragons", [{"tracks": [real]}, {"tracks": [other, odd, homage]}])["tracks"]]
    assert got[0] == "gw_ext_dz_1" and got.index("gw_ext_it_4") > got.index("gw_ext_it_2")
