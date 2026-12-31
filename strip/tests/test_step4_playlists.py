"""Step four: YouTube Music playlists, with each song matched to its Deezer copy."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from cadence_strip import app as app_module
from cadence_strip.app import create_app
from cadence_strip.sources.youtube import BROWSE_URL, clean_title, playlist_card, sized_thumb, song_rows
from tests.test_step1_apple import KEY, cfg_header
from tests.test_step2_deezer_blend import AFTER_HOURS, WEEKND, dz_track

PL = "VLRDCLAK5uy_lGEOjy5U8xV41C8_LyqNnAZKOH6sGyutI"
COVER = "https://yt3.googleusercontent.com/abc=w60-h60-l90-rj"


def text(t: str, browse: str = "") -> dict:
    run: dict = {"text": t}
    if browse:
        run["navigationEndpoint"] = {"browseEndpoint": {"browseId": browse}}
    return {"runs": [run]}


def song(video: str, title: str, artist: str, length: str = "3:20") -> dict:
    return {"musicResponsiveListItemRenderer": {
        "playlistItemData": {"videoId": video},
        "flexColumns": [{"musicResponsiveListItemFlexColumnRenderer": {"text": text(title)}},
                        {"musicResponsiveListItemFlexColumnRenderer": {"text": text(artist, "UCartist")}},
                        {"musicResponsiveListItemFlexColumnRenderer": {"text": {}}}],
        "fixedColumns": [{"musicResponsiveListItemFixedColumnRenderer": {"text": text(length)}}],
        "thumbnail": {"musicThumbnailRenderer": {"thumbnail": {"thumbnails": [{"url": f"https://i.ytimg.com/vi/{video}/hqdefault.jpg"}]}}},
    }}


def playlist_page(*rows: dict, title: str = "Bubble Pop") -> dict:
    return {"contents": {"twoColumnBrowseResultsRenderer": {
        "tabs": [{"tabRenderer": {"content": {"sectionListRenderer": {"contents": [{"musicResponsiveHeaderRenderer": {
            "title": text(title), "subtitle": text("Playlist • 2026"),
            "thumbnail": {"musicThumbnailRenderer": {"thumbnail": {"thumbnails": [{"url": COVER}]}}}}}]}}}}],
        "secondaryContents": {"sectionListRenderer": {"contents": [{"musicPlaylistShelfRenderer": {"contents": list(rows)}}]}},
    }}}


def card(browse: str, title: str) -> dict:
    return {"musicTwoRowItemRenderer": {"title": text(title), "subtitle": text("Sabrina Carpenter, Dua Lipa"),
            "navigationEndpoint": {"browseEndpoint": {"browseId": browse}},
            "thumbnailRenderer": {"musicThumbnailRenderer": {"thumbnail": {"thumbnails": [{"url": COVER}]}}}}}


def shelf(title: str, *items: dict) -> dict:
    return {"musicCarouselShelfRenderer": {"header": {"musicCarouselShelfBasicHeaderRenderer": {"title": text(title)}}, "contents": list(items)}}


def genres_page() -> dict:
    return {"contents": [{"gridRenderer": {"items": [
        {"musicNavigationButtonRenderer": {"buttonText": text(g), "clickCommand": {"browseEndpoint": {"browseId": "FEmusic_moods_and_genres_category", "params": g}}}}
        for g in ("Pop", "Hip-hop", "Metal")
    ]}}]}


@pytest.fixture
async def client():
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            c.app = app  # type: ignore[attr-defined]
            yield c


def test_video_titles_lose_official_video_and_the_artist_name():
    assert clean_title("The Weeknd - Blinding Lights (Official Video)", "The Weeknd") == "Blinding Lights"
    assert clean_title("Espresso", "Sabrina Carpenter") == "Espresso"
    assert clean_title("Rose - APT. (Lyrics)", "ROSÉ, Bruno Mars") == "APT."
    assert clean_title("Love Me Not - Remix", "Ravyn Lenae") == "Love Me Not - Remix"  # Not the artist's name.


def test_song_rows_and_cards():
    rows = song_rows([song("aaaaaaaaaaa", "Wood", "Taylor Swift", "2:35"), {"continuationItemRenderer": {}}, song("bad", "x", "y")])
    assert rows == [{"video": "aaaaaaaaaaa", "title": "Wood", "artist": "Taylor Swift", "album": "", "duration": 155,
                     "cover": "https://i.ytimg.com/vi/aaaaaaaaaaa/hqdefault.jpg"}]
    assert playlist_card(card(PL, "Bubble Pop")["musicTwoRowItemRenderer"])["id"] == f"gw_yt_pl_{PL}"
    assert playlist_card(card("MPREb_album123", "An album")["musicTwoRowItemRenderer"]) is None  # Albums aren't playlists.
    assert sized_thumb(COVER, 600) == "https://yt3.googleusercontent.com/abc=w600-h600-l90-rj"


@respx.mock
async def test_featured_playlists_come_from_each_genre_page(client):
    def answer(request: httpx.Request) -> httpx.Response:
        import json
        body = json.loads(request.content)
        if body.get("browseId") == "FEmusic_moods_and_genres":
            return httpx.Response(200, json=genres_page())
        if body.get("params") == "Pop":
            return httpx.Response(200, json={"contents": [shelf("Featured playlists", *(card(f"VLpop{i}xxxxxxxxxx", f"Pop {i}") for i in range(5))), shelf("Community playlists", card("VLcommunityxxxxxx", "Someone's"))]})
        if body.get("params") == "Hip-hop":
            return httpx.Response(200, json={"contents": [shelf("Featured playlists", card("VLhiphopxxxxxxxxx", "Rap Caviar-ish"))]})
        return httpx.Response(404)

    route = respx.post(BROWSE_URL).mock(side_effect=answer)
    no_warmup = {"X-Cadence-Config": cfg_header(disabledModules=["deezer"])}  # Only the list pages are counted here.
    body = (await client.get("/playlists", params={"user": "tester"}, headers=no_warmup)).json()
    assert [p["name"] for p in body["playlists"]] == ["Pop 0", "Pop 1", "Pop 2", "Rap Caviar-ish"]
    assert body["playlists"][0]["owner"] == "YouTube Music" and "_cover" not in body["playlists"][0]
    calls = route.call_count
    await client.get("/playlists", headers=no_warmup)
    assert route.call_count == calls  # Remembered.
    cover = respx.get("https://yt3.googleusercontent.com/abc=w300-h300-l90-rj").respond(content=b"img", headers={"content-type": "image/jpeg"})
    assert (await client.get(f"/cover/gw_yt_pl_VLpop0xxxxxxxxxx", params={"size": 300})).content == b"img"
    assert cover.called


@respx.mock
async def test_playlists_follow_the_setting_and_the_switch(client):
    respx.post(BROWSE_URL).respond(json={"contents": [card("VLchartxxxxxxxxxx", "Top 100 Songs")]})
    charts = await client.get("/playlists", headers={"X-Cadence-Config": cfg_header(youtubePlaylists="charts", youtubeCountry="IN")})
    assert [p["name"] for p in charts.json()["playlists"]] == ["Top 100 Songs"]
    import json
    assert json.loads(respx.calls.last.request.content)["context"]["client"]["gl"] == "IN"
    none = await client.get("/playlists", headers={"X-Cadence-Config": cfg_header(youtubePlaylists="none")})
    off = await client.get("/playlists", headers={"X-Cadence-Config": cfg_header(disabledModules=["youtube"])})
    assert none.status_code == off.status_code == 204


@respx.mock
async def test_a_playlist_opens_with_its_songs_matched_to_deezer(client):
    respx.post(BROWSE_URL).respond(json=playlist_page(
        song("aaaaaaaaaaa", "The Weeknd - Blinding Lights (Official Video)", "The Weeknd"),
        song("bbbbbbbbbbb", "Only On YouTube", "Someone"),
        song("aaaaaaaaaaa", "Blinding Lights", "The Weeknd"),  # The same song twice.
    ))
    respx.get("https://api.deezer.com/search", params={"q": 'artist:"The Weeknd" track:"Blinding Lights"'}).respond(
        json={"data": [dz_track(11, "Blinding Lights", 984_833)]})
    respx.get("https://api.deezer.com/search").respond(json={"data": []})
    body = (await client.get(f"/playlists/gw_yt_pl_{PL}")).json()
    assert body["name"] == "Bubble Pop" and body["owner"] == "YouTube Music" and body["coverArt"] == f"gw_yt_pl_{PL}"
    first, second = body["tracks"]
    assert (first["id"], first["albumId"], first["artistId"]) == ("gw_ext_dz_11", f"gw_ext_al_{AFTER_HOURS['id']}", f"gw_ext_ar_{WEEKND['id']}")
    assert second == {"id": "gw_ext_ytv_bbbbbbbbbbb", "albumId": "gw_ext_ytal_bbbbbbbbbbb", "artistId": "gw_ext_ytar_bbbbbbbbbbb",
                      "title": "Only On YouTube", "artist": "Someone", "album": "",
                      "duration": 200, "suffix": "m4a", "contentType": "audio/mp4", "coverArt": "gw_ext_ytv_bbbbbbbbbbb"}
    assert body["songCount"] == 2
    strip = client.app.state.strip  # type: ignore[attr-defined]
    assert strip.cache.get("ytv:gw_ext_dz_11") == (True, "aaaaaaaaaaa")  # Step five plays this exact video.
    item = (await client.get("/catalog/items/gw_ext_ytv_bbbbbbbbbbb")).json()
    assert item["title"] == "Only On YouTube"
    still = respx.get("https://i.ytimg.com/vi/bbbbbbbbbbb/hqdefault.jpg").respond(content=b"jpg", headers={"content-type": "image/jpeg"})
    assert (await client.get("/cover/gw_ext_ytv_bbbbbbbbbbb")).status_code == 200 and still.called


@respx.mock
async def test_slow_matches_finish_in_the_background_for_next_time(client, monkeypatch):
    monkeypatch.setattr(app_module, "_MATCH_BUDGET", 0.05)
    respx.post(BROWSE_URL).respond(json=playlist_page(song("aaaaaaaaaaa", "Blinding Lights", "The Weeknd")))

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={"data": [dz_track(11, "Blinding Lights", 984_833)]})

    respx.get("https://api.deezer.com/search").mock(side_effect=slow)
    first = (await client.get(f"/playlists/gw_yt_pl_{PL}")).json()
    assert first["tracks"][0]["id"] == "gw_ext_ytv_aaaaaaaaaaa"  # Shown at once as the YouTube song.
    await asyncio.sleep(0.5)
    again = (await client.get(f"/playlists/gw_yt_pl_{PL}")).json()
    assert again["tracks"][0]["id"] == "gw_ext_dz_11"


@respx.mock
async def test_without_deezer_songs_stay_youtube_songs(client):
    respx.post(BROWSE_URL).respond(json=playlist_page(song("aaaaaaaaaaa", "Blinding Lights", "The Weeknd")))
    deezer = respx.get("https://api.deezer.com/search")
    body = (await client.get(f"/playlists/gw_yt_pl_{PL}", headers={"X-Cadence-Config": cfg_header(disabledModules=["deezer"])})).json()
    assert body["tracks"][0]["id"] == "gw_ext_ytv_aaaaaaaaaaa" and not deezer.called


async def test_unknown_ids_are_not_found(client):
    assert (await client.get("/playlists/gw_yt_pl_nope")).status_code == 404
    assert (await client.get("/catalog/items/gw_ext_ytv_aaaaaaaaaaa")).status_code == 404  # Never seen.


@respx.mock
async def test_showing_the_list_matches_its_songs_ahead_of_time(client):
    import json

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("browseId") == "FEmusic_charts":
            return httpx.Response(200, json={"contents": [card(PL, "Top Songs")]})
        return httpx.Response(200, json=playlist_page(song("aaaaaaaaaaa", "What Lovers Do ft. SZA (Official Video)", "Maroon 5")))

    respx.post(BROWSE_URL).mock(side_effect=answer)
    found = respx.get("https://api.deezer.com/search", params={"q": 'artist:"Maroon 5" track:"What Lovers Do"'}).respond(
        json={"data": [dz_track(77, "What Lovers Do (feat. SZA)", 700_000, artist={"id": 5, "name": "Maroon 5"})]})
    await client.get("/playlists", headers={"X-Cadence-Config": cfg_header(youtubePlaylists="charts")})
    for _ in range(50):
        await asyncio.sleep(0.02)
        if found.called and not client.app.state.strip.warming:  # type: ignore[attr-defined]
            break
    assert client.app.state.strip.cache.get("ytm3:aaaaaaaaaaa")[1]["id"] == "gw_ext_dz_77"  # type: ignore[attr-defined]


@respx.mock
async def test_an_unmatched_songs_album_and_artist_are_found_when_tapped(client, monkeypatch):
    monkeypatch.setattr(app_module, "_MATCH_BUDGET", 0)
    respx.post(BROWSE_URL).respond(json=playlist_page(song("aaaaaaaaaaa", "Gehra Hua", "Arijit Singh, Shashwat Sachdev")))
    respx.get("https://api.deezer.com/search").mock(side_effect=[
        httpx.Response(200, json={"data": []}),  # The playlist's own quick look finds nothing in time.
    ])
    first = (await client.get(f"/playlists/gw_yt_pl_{PL}", headers={"X-Cadence-Config": cfg_header(disabledModules=["apple"])})).json()["tracks"][0]
    assert (first["albumId"], first["artistId"]) == ("gw_ext_ytal_aaaaaaaaaaa", "gw_ext_ytar_aaaaaaaaaaa")
    strip = client.app.state.strip  # type: ignore[attr-defined]
    strip.cache.set("ytm3:aaaaaaaaaaa", {}, 0.001, disk=False)  # Forget the quick look's miss.
    await asyncio.sleep(0.01)
    arijit = {"id": 459320, "name": "Arijit Singh", "type": "artist"}
    vocals = dz_track(1, "Gehra Hua (Vocals Only)", 900_000, artist=arijit, album={"id": 9, "title": "Gehra Hua (Vocals Only)", "type": "album"})
    real = dz_track(2, "Gehra Hua", 500_000, artist=arijit, album={"id": 8, "title": "Dhurandhar", "type": "album"})
    respx.get("https://api.deezer.com/search").respond(json={"data": [vocals, real]})
    respx.get("https://api.deezer.com/album/8").respond(json={"id": 8, "title": "Dhurandhar", "type": "album", "artist": arijit, "record_type": "album"})
    respx.get("https://api.deezer.com/album/8/tracks").respond(json={"data": [real], "total": 1})
    album = (await client.get("/catalog/items/gw_ext_ytal_aaaaaaaaaaa")).json()
    assert (album["id"], album["name"]) == ("gw_ext_al_8", "Dhurandhar")  # The plain song's album, not "Vocals Only".
    respx.get("https://api.deezer.com/search/artist").respond(json={"data": [arijit | {"nb_fan": 10}, {"id": 3, "name": "Arijit Singh Fans", "type": "artist"}]})
    respx.get("https://api.deezer.com/artist/459320").respond(json=arijit)
    respx.get("https://api.deezer.com/artist/459320/albums").respond(json={"data": [{"id": n, "title": f"Album {n}", "type": "album", "record_type": "album", "fans": 9} for n in range(1, 6)], "total": 5})
    artist = (await client.get("/catalog/items/gw_ext_ytar_aaaaaaaaaaa", headers={"X-Cadence-Config": cfg_header(disabledModules=["apple"])})).json()
    assert artist["id"] == "gw_ext_ar_459320" and artist["albumCount"] == 5


@pytest.mark.parametrize(("artist", "title", "deezer_rows", "expect"), [
    ("Anuv Jain", "Arz Kiya Hai", [("Arz Kiya Hai | Coke Studio Bharat", "Anuv Jain")], 0),
    ("Jonita Gandhi, Akshath", "nadaaniyan (with Jonita Gandhi)", [("Nadaaniyan (Title Song)", "Sachin-Jigar"), ("nadaaniyan (with Jonita Gandhi)", "Akshath")], 1),
    ("Arijit Singh", "Yeh Awarapan", [('Yeh Awarapan (From "Awarapan 2")', "Amaal Mallik")], 0),  # Credits name Arijit.
    ("Juan Luis Guerra 4.40", "Si Tú Me Quieres", [("Si Tú Me Quieres", "Fonseca")], None),  # Credits don't.
    ("Someone", "Hello", [("Hello", "Adele")], None),  # A one-word title by someone else is not trusted.
    ("Arijit Singh", "Gehra Hua", [("Gehra Hua (Vocals Only)", "Arijit Singh"), ("Gehra Hua", "Arijit Singh")], 1),
])
async def test_matching_handles_how_deezer_names_songs(artist, title, deezer_rows, expect):
    from cadence_strip.cache import TtlCache
    from cadence_strip.sources.deezer import Deezer

    rows = [dz_track(i + 1, t, 1000 - i, artist={"id": 100 + i, "name": a}) for i, (t, a) in enumerate(deezer_rows)]
    with respx.mock:
        respx.get("https://api.deezer.com/search").respond(json={"data": rows})
        respx.get("https://api.deezer.com/track/1").respond(json={"id": 1, "title": "x", "type": "track", "contributors": [
            {"name": rows[0]["artist"]["name"]}, *([{"name": "Arijit Singh"}] if artist == "Arijit Singh" else [])]})
        async with httpx.AsyncClient() as http:
            got = await Deezer(http, TtlCache(50)).find_track(artist, title)
    assert (got or {}).get("id") == (f"gw_ext_dz_{expect + 1}" if expect is not None else None)
