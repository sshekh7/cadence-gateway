"""Step one: the strip's base, and Apple Music search, albums, artists and artwork. Apple is replaced by fixed answers."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
import respx

from cadence_strip import ranking
from cadence_strip.app import create_app
from cadence_strip.request_config import parse_config

KEY = "test-key"


def cfg_header(**data: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def song(track_id: int, name: str, artist: str = "Kendrick Lamar", **extra: object) -> dict:
    return {
        "wrapperType": "track",
        "kind": "song",
        "trackId": track_id,
        "trackName": name,
        "artistName": artist,
        "artistId": 368183298,
        "collectionId": extra.pop("collectionId", 1440881722),
        "collectionName": extra.pop("collectionName", "DAMN."),
        "trackTimeMillis": 177000,
        "releaseDate": "2017-03-30T07:00:00Z",
        "primaryGenreName": "Hip-Hop/Rap",
        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/x/100x100bb.jpg",
        **extra,
    }


def album(collection_id: int, name: str, released: str = "2017-04-14T07:00:00Z", **extra: object) -> dict:
    return {
        "wrapperType": "collection",
        "collectionType": "Album",
        "collectionId": collection_id,
        "collectionName": name,
        "artistName": "Kendrick Lamar",
        "artistId": 368183298,
        "trackCount": 14,
        "releaseDate": released,
        "primaryGenreName": "Hip-Hop/Rap",
        "artworkUrl100": f"https://is1-ssl.mzstatic.com/image/thumb/{collection_id}/100x100bb.jpg",
        **extra,
    }


ARTIST = {"wrapperType": "artist", "artistType": "Artist", "artistName": "Kendrick Lamar", "artistId": 368183298}


@pytest.fixture
async def client():
    """The strip with only Apple on, as the server would ask when Deezer is switched off."""
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            c.headers["X-Cadence-Config"] = cfg_header(disabledModules=["deezer", "youtube"])
            yield c


# -- the strip's base ------------------------------------------------------------------------------------------------


def test_config_header_is_base64url_json():
    cfg = parse_config(cfg_header(disabledModules=["apple"], appleCountry="GB"))
    assert not cfg.allows("apple")
    assert cfg.setting("appleCountry") == "GB"


def test_broken_config_header_is_ignored():
    assert parse_config("%%%not base64%%%").allows("apple")
    assert parse_config(base64.urlsafe_b64encode(b"[1,2]").decode()).allows("apple")


async def test_manifest_lists_apple_with_its_own_switch(client):
    res = await client.get("/manifest.json")
    assert res.status_code == 200
    body = res.json()
    assert body["idPrefixes"] == ["gw_"]
    assert [m["id"] for m in body["modules"]] == ["deezer", "apple", "youtube", "jiosaavn"]
    assert "lyrics" not in body["capabilities"]  # The server's own LRCLIB does lyrics now.


async def test_wrong_key_is_refused(client):
    res = await client.get("/manifest.json", headers={"Authorization": "Bearer nope"})
    assert res.status_code == 401
    assert res.json()["error"] == "unauthorized"


async def test_health_needs_no_key(client):
    res = await client.get("/health", headers={"Authorization": ""})
    assert res.status_code == 200


# -- search -----------------------------------------------------------------------------------------------------------


@respx.mock
async def test_search_puts_the_typed_song_first_and_drops_knockoffs_and_clean_copies(client):
    respx.get("https://itunes.apple.com/search", params={"entity": "song,album"}).respond(
        json={
            "results": [
                song(1, "Not Like Us", collectionId=2, collectionName="Not Like Us - Single"),
                song(2, "Humble (In the Style of Kendrick Lamar) [Karaoke Version]", artist="Karaoke Hits"),
                song(3, "HUMBLE.", trackExplicitness="cleaned"),
                song(4, "HUMBLE.", trackExplicitness="explicit"),
                album(1440881722, "DAMN."),
            ]
        }
    )
    respx.get("https://itunes.apple.com/search", params={"entity": "musicArtist"}).respond(json={"results": [ARTIST]})
    res = await client.get("/catalog/search", params={"q": "kendrick lamar humble"})
    assert res.status_code == 200
    body = res.json()
    titles = [t["title"] for t in body["tracks"]]
    assert titles[0] == "HUMBLE."
    assert body["tracks"][0]["id"] == "gw_ext_it_4"  # The explicit copy, not the clean one.
    assert titles.count("HUMBLE.") == 1
    assert titles[-1].startswith("Humble (In the Style")
    assert body["albums"][0] == {
        "id": "gw_ext_it_al_1440881722",
        "title": "DAMN.",
        "name": "DAMN.",
        "artist": "Kendrick Lamar",
        "songCount": 14,
        "coverArt": "gw_ext_it_al_1440881722",
        "releaseTypes": ["Album"],
        "artistId": "gw_ext_it_ar_368183298",
        "year": 2017,
        "genre": "Hip-Hop/Rap",
    }
    assert body["artists"] == [{"id": "gw_ext_it_ar_368183298", "name": "Kendrick Lamar", "coverArt": "gw_ext_it_ar_368183298"}]
    assert all(not k.startswith("_") for t in body["tracks"] for k in t)


@respx.mock
async def test_search_is_cached_so_apple_is_asked_once(client):
    route = respx.get("https://itunes.apple.com/search").respond(json={"results": [song(4, "HUMBLE.")]})
    for _ in range(3):
        assert (await client.get("/catalog/search", params={"q": "humble"})).status_code == 200
    assert route.call_count == 2  # Songs and albums together, artists on their own; then only the cache.


async def test_search_with_apple_switched_off_answers_nothing(client):
    res = await client.get(
        "/catalog/search", params={"q": "humble"}, headers={"X-Cadence-Config": cfg_header(disabledModules=["apple", "deezer", "youtube"])}
    )
    assert res.status_code == 204


@respx.mock
async def test_apple_saying_too_many_is_a_quiet_miss_and_shows_in_the_manifest(client):
    respx.get("https://itunes.apple.com/search").respond(status_code=403)
    res = await client.get("/catalog/search", params={"q": "humble"})
    assert res.status_code == 204
    manifest = (await client.get("/manifest.json")).json()
    assert {m["id"]: m["status"] for m in manifest["modules"]}["apple"] == "error"


@respx.mock
async def test_singles_and_eps_are_named_without_the_suffix(client):
    respx.get("https://itunes.apple.com/search", params={"entity": "song,album"}).respond(
        json={"results": [album(7, "luther - Single"), album(8, "Black Friday - EP")]}
    )
    respx.get("https://itunes.apple.com/search", params={"entity": "musicArtist"}).respond(json={"results": []})
    body = (await client.get("/catalog/search", params={"q": "kendrick", "type": "album"})).json()
    assert [(a["title"], a["releaseTypes"]) for a in body["albums"]] == [("luther", ["Single"]), ("Black Friday", ["EP"])]
    assert body["tracks"] == [] and body["artists"] == []


@respx.mock
async def test_country_setting_is_used(client):
    route = respx.get("https://itunes.apple.com/search").respond(json={"results": []})
    await client.get("/catalog/search", params={"q": "x"}, headers={"X-Cadence-Config": cfg_header(appleCountry="in", disabledModules=["deezer", "youtube"])})
    assert all(call.request.url.params["country"] == "IN" for call in route.calls)


# -- albums and artists ---------------------------------------------------------------------------------------------


@respx.mock
async def test_album_has_every_song_in_disc_and_track_order(client):
    respx.get("https://itunes.apple.com/lookup").respond(
        json={
            "results": [
                album(1440881722, "DAMN."),
                song(12, "Second disc", discNumber=2, trackNumber=1),
                song(11, "Two", discNumber=1, trackNumber=2),
                song(10, "One", discNumber=1, trackNumber=1),
            ]
        }
    )
    res = await client.get("/catalog/items/gw_ext_it_al_1440881722")
    assert res.status_code == 200
    body = res.json()
    assert [t["title"] for t in body["tracks"]] == ["One", "Two", "Second disc"]
    assert body["songCount"] == 3
    assert body["duration"] == 3 * 177
    assert all(t["albumId"] == "gw_ext_it_al_1440881722" for t in body["tracks"])


@respx.mock
async def test_artist_has_albums_newest_first_without_clean_copies(client):
    respx.get("https://itunes.apple.com/lookup").respond(
        json={
            "results": [
                ARTIST,
                album(1, "DAMN.", "2017-04-14T07:00:00Z", collectionExplicitness="cleaned"),
                album(2, "GNX", "2024-11-22T08:00:00Z"),
                album(3, "DAMN.", "2017-04-14T07:00:00Z", collectionExplicitness="explicit"),
                album(4, "Someone else's album", artistId=999),
            ]
        }
    )
    body = (await client.get("/catalog/items/gw_ext_it_ar_368183298")).json()
    assert body["name"] == "Kendrick Lamar"
    assert [a["id"] for a in body["albums"]] == ["gw_ext_it_al_2", "gw_ext_it_al_3"]
    assert body["albumCount"] == 2


@respx.mock
async def test_unknown_items_are_a_normal_miss(client):
    respx.get("https://itunes.apple.com/lookup").respond(json={"results": []})
    assert (await client.get("/catalog/items/gw_ext_it_al_1")).status_code == 404
    assert (await client.get("/catalog/items/somebody_else_1")).status_code == 404


# -- artwork ----------------------------------------------------------------------------------------------------------


@respx.mock
async def test_album_cover_comes_at_the_size_asked_for(client):
    respx.get("https://itunes.apple.com/lookup").respond(json={"results": [album(5, "GNX")]})
    image = respx.get("https://is1-ssl.mzstatic.com/image/thumb/5/300x300bb.jpg").respond(
        content=b"jpeg-bytes", headers={"Content-Type": "image/jpeg"}
    )
    res = await client.get("/cover/gw_ext_it_al_5", params={"size": 300})
    assert res.status_code == 200
    assert res.content == b"jpeg-bytes"
    assert res.headers["content-type"] == "image/jpeg"
    await client.get("/cover/gw_ext_it_al_5", params={"size": 300})
    assert image.call_count == 1


@respx.mock
async def test_artist_photo_comes_from_the_artist_page_cropped_square(client):
    respx.get(url__startswith="https://music.apple.com/us/artist/368183298").respond(
        text='<meta property="og:image" content="https://is1-ssl.mzstatic.com/image/thumb/a/1200x630cw.png">'
    )
    photo = respx.get("https://is1-ssl.mzstatic.com/image/thumb/a/400x400cc.jpg").respond(
        content=b"photo", headers={"Content-Type": "image/jpeg"}
    )
    res = await client.get("/cover/gw_ext_it_ar_368183298", params={"size": 400})
    assert res.status_code == 200 and photo.called


def test_ranking_folds_accents():
    items = [{"title": "Halo", "artist": "Someone"}, {"title": "Halo", "artist": "Beyoncé"}]
    assert ranking.rank(items, "beyonce halo", "track")[0]["artist"] == "Beyoncé"


def test_lullaby_album_naming_the_artist_doesnt_count_as_the_artist():
    items = [
        {"title": "HUMBLE.", "artist": "Twinkle Twinkle Little Rock Star", "album": "Lullaby Renditions of Kendrick Lamar"},
        {"title": "Alright", "artist": "Kendrick Lamar", "album": "To Pimp a Butterfly"},
        {"title": "HUMBLE.", "artist": "Kendrick Lamar", "album": "DAMN."},
    ]
    assert [i["artist"][:8] for i in ranking.rank(items, "kendrick lamar humble", "track")] == ["Kendrick", "Kendrick", "Twinkle "]


def test_plain_recording_beats_remix_and_kids_versions():
    items = [
        {"title": "Blinding Lights (Remix)", "artist": "The Weeknd & ROSALÍA"},
        {"title": "Blinding Lights", "artist": "KIDZ BOP Kids"},
        {"title": "Blinding Lights", "artist": "The Weeknd"},
    ]
    assert ranking.rank(items, "blinding lights", "track")[0]["artist"] == "The Weeknd"
    assert ranking.rank(items, "blinding lights remix", "track")[0]["title"] == "Blinding Lights (Remix)"


def test_taylors_version_is_not_a_variant():
    items = [{"title": "Love Story (Taylor's Version)", "artist": "Taylor Swift"}, {"title": "Love Story", "artist": "Cover Band"}]
    assert ranking.rank(items, "love story taylor swift", "track")[0]["artist"] == "Taylor Swift"


def test_artist_whose_name_was_typed_comes_first():
    tracks = [{"title": "HUMBLE.", "artist": "Kendrick Lamar", "artistId": "gw_ext_it_ar_1"}]
    found = [{"id": "gw_ext_it_ar_2", "name": "E-40"}, {"id": "gw_ext_it_ar_3", "name": "Humble"}]
    assert [a["name"] for a in ranking.artists_for("kendrick lamar humble", found, tracks, [])] == ["Kendrick Lamar", "Humble"]


# -- staying under Apple's limit --------------------------------------------------------------------------------------


async def test_pacer_skips_requests_over_the_limit_instead_of_getting_shut_out():
    from cadence_strip.sources.apple import Pacer

    now = [1000.0]
    pacer = Pacer(per_minute=3, clock=lambda: now[0])
    assert [await pacer.turn(max_wait=0) for _ in range(4)] == [True, True, True, False]
    now[0] += 61
    assert await pacer.turn(max_wait=0)


@respx.mock
async def test_search_naming_an_artist_needs_one_apple_request(client):
    route = respx.get("https://itunes.apple.com/search").respond(json={"results": [song(4, "HUMBLE.")]})
    body = (await client.get("/catalog/search", params={"q": "humble kendrick lamar"})).json()
    assert route.call_count == 1
    assert body["artists"][0]["name"] == "Kendrick Lamar"


@respx.mock
async def test_answers_survive_a_restart(tmp_path):
    route = respx.get("https://itunes.apple.com/lookup").respond(json={"results": [album(5, "GNX"), song(1, "one")]})
    for _ in range(2):
        app = create_app(api_key=KEY, data_dir=tmp_path, typing_hold=0)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://s") as c:
                res = await c.get("/catalog/items/gw_ext_it_al_5", headers={"Authorization": f"Bearer {KEY}"})
                assert res.json()["title"] == "GNX"
    assert route.call_count == 1


@respx.mock
async def test_misses_are_not_kept_on_disk(tmp_path):
    route = respx.get("https://itunes.apple.com/lookup").respond(json={"results": []})
    for _ in range(2):
        app = create_app(api_key=KEY, data_dir=tmp_path, typing_hold=0)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://s") as c:
                await c.get("/catalog/items/gw_ext_it_al_5", headers={"Authorization": f"Bearer {KEY}"})
    assert route.call_count == 2
