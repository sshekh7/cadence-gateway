"""Radio: songs like the one playing (YouTube Music's radio) and an artist's top songs (Deezer)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from cadence_strip.app import create_app
from cadence_strip.sources.ytaudio import MUSIC_SEARCH_URL, NEXT_URL, radio_rows
from tests.test_step1_apple import KEY, cfg_header
from tests.test_step5_playback import dz_song, ytm_page


def radio_page(*rows: tuple[str, str, str, str, str]) -> dict:
    def item(video, title, artist, album, length):
        byline = [{"text": artist}, {"text": " • "}]
        byline += [{"text": album}, {"text": " • "}, {"text": "2020"}] if album else [{"text": "1.2B views"}]
        return {"playlistPanelVideoRenderer": {"videoId": video, "title": {"runs": [{"text": title}]},
                                               "longBylineText": {"runs": byline}, "lengthText": {"runs": [{"text": length}]},
                                               "thumbnail": {"thumbnails": [{"url": "small"}, {"url": f"https://i.ytimg.com/{video}.jpg"}]}}}
    return {"contents": {"singleColumnMusicWatchNextResultsRenderer": {"tabbedRenderer": {"watchNextTabbedResultsRenderer": {"tabs": [
        {"tabRenderer": {"content": {"musicQueueRenderer": {"content": {"playlistPanelRenderer": {"contents": [item(*r) for r in rows]}}}}}}]}}}}}


RADIO = radio_page(
    ("ccccccccccc", "Blinding Lights", "The Weeknd", "After Hours", "3:22"),
    ("sssssssssss", "Save Your Tears", "The Weeknd", "After Hours", "3:36"),
    ("ggggggggggg", "Ghost", "Justin Bieber", "Justice", "2:34"),
    ("vvvvvvvvvvv", "Some Live Video", "A Band", "", "4:00"),
)


@pytest.fixture
async def client():
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            yield c


def test_radio_rows_have_artist_album_and_length():
    rows = radio_rows(RADIO)
    assert rows[1] == {"video": "sssssssssss", "title": "Save Your Tears", "artist": "The Weeknd", "album": "After Hours",
                       "duration": 216, "cover": "https://i.ytimg.com/sssssssssss.jpg"}
    assert rows[3]["album"] == ""  # A video's byline has views, not an album.


def mock_deezer_matches():
    """Deezer knows "Save Your Tears"; nothing else."""
    def answer(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "").lower()
        if "save your tears" in q:
            return httpx.Response(200, json={"data": [dz_song(21, "Save Your Tears", "The Weeknd", 215) | {"rank": 900000}]})
        return httpx.Response(200, json={"data": []})
    respx.get("https://api.deezer.com/search").mock(side_effect=answer)


@respx.mock
async def test_songs_like_a_library_song(client):
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22")))
    radio = respx.post(NEXT_URL).respond(json=RADIO)
    mock_deezer_matches()
    res = await client.get("/catalog/similar", params={"title": "Blinding Lights", "artist": "The Weeknd", "duration": 200, "limit": 10})
    tracks = res.json()["tracks"]
    assert json.loads(radio.calls[0].request.content)["playlistId"] == "RDAMVMccccccccccc"
    assert [t["title"] for t in tracks] == ["Save Your Tears", "Ghost", "Some Live Video"]  # Not the song itself.
    assert tracks[0]["id"] == "gw_ext_dz_21"  # Matched: opens and plays like any Deezer song.
    assert tracks[1]["id"] == "gw_ext_ytv_ggggggggggg"  # Not on Deezer: still plays, from YouTube.
    again = await client.get("/catalog/similar", params={"title": "Blinding Lights", "artist": "The Weeknd", "duration": 200, "limit": 1})
    assert [t["id"] for t in again.json()["tracks"]] == ["gw_ext_dz_21"] and radio.call_count == 1  # Remembered.


@respx.mock
async def test_songs_like_a_playlist_song_use_that_video(client):
    search = respx.post(MUSIC_SEARCH_URL)
    radio = respx.post(NEXT_URL).respond(json=RADIO)
    mock_deezer_matches()
    strip = client._transport.app.state.strip  # type: ignore[attr-defined]
    strip.cache.set("ytrow:ccccccccccc", {"video": "ccccccccccc", "title": "Blinding Lights", "artist": "The Weeknd"}, 3600)
    res = await client.get("/catalog/similar", params={"id": "gw_ext_ytv_ccccccccccc", "title": "x", "artist": "y"})
    assert res.status_code == 200 and not search.called
    assert json.loads(radio.calls[0].request.content)["videoId"] == "ccccccccccc"


@respx.mock
async def test_a_music_video_from_youtube_results_gets_the_songs_radio(client):
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22")))
    radio = respx.post(NEXT_URL).respond(json=RADIO)
    mock_deezer_matches()
    strip = client._transport.app.state.strip  # type: ignore[attr-defined]
    strip.cache.set("ytrow:4NRXx6U8ABQ", {"video": "4NRXx6U8ABQ", "albumId": "gw_yt_q_Ymw", "artist": "The Weeknd",
                                          "title": "The Weeknd - Blinding Lights (Official Video)"}, 3600)
    res = await client.get("/catalog/similar", params={"id": "gw_ext_ytv_4NRXx6U8ABQ"})
    assert res.status_code == 200 and json.loads(radio.calls[0].request.content)["videoId"] == "ccccccccccc"


@respx.mock
async def test_a_video_that_is_not_a_song_gets_no_radio(client):
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ppppppppppp", "Pro", "Some Band", "3:00")))
    radio = respx.post(NEXT_URL).respond(json=RADIO)
    strip = client._transport.app.state.strip  # type: ignore[attr-defined]
    strip.cache.set("ytrow:ohqxP8EEumo", {"video": "ohqxP8EEumo", "albumId": "gw_yt_q_bWs", "artist": "Marques Brownlee",
                                          "title": "iPhone 18 Pro Review: All About That Chip"}, 3600)
    res = await client.get("/catalog/similar", params={"id": "gw_ext_ytv_ohqxP8EEumo"})
    assert res.status_code == 204 and not radio.called  # The library answers on its own.


@respx.mock
async def test_songs_like_a_deezer_song_without_a_name(client):
    respx.get("https://api.deezer.com/track/11").respond(json=dz_song(11, "Blinding Lights", "The Weeknd", 200))
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22")))
    respx.post(NEXT_URL).respond(json=RADIO)
    mock_deezer_matches()
    res = await client.get("/catalog/similar", params={"id": "gw_ext_dz_11"})
    assert [t["title"] for t in res.json()["tracks"]][0] == "Save Your Tears"


@respx.mock
async def test_radio_is_quiet_when_off_busy_or_unknown(client):
    off = await client.get("/catalog/similar", params={"title": "a", "artist": "b"}, headers={"X-Cadence-Config": cfg_header(disabledModules=["youtube"])})
    assert off.status_code == 204
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page())
    assert (await client.get("/catalog/similar", params={"title": "Unknown", "artist": "Nobody"})).status_code == 204
    respx.post(MUSIC_SEARCH_URL).respond(status_code=429)
    assert (await client.get("/catalog/similar", params={"title": "Other", "artist": "Nobody"})).status_code == 204


TOP = {"data": [dz_song(1, "Blinding Lights", "The Weeknd", 200), dz_song(2, "Save Your Tears (Remix)", "The Weeknd", 191),
                dz_song(3, "Starboy", "The Weeknd", 230), dz_song(4, "Save Your Tears", "The Weeknd", 215)]}


@respx.mock
async def test_top_songs_by_name_one_version_each(client):
    respx.get("https://api.deezer.com/search/artist").respond(json={"data": [
        {"id": 99, "type": "artist", "name": "The Weeknd Tribute", "nb_fan": 10},
        {"id": 4050205, "type": "artist", "name": "The Weeknd", "nb_fan": 40_000_000}]})
    top = respx.get("https://api.deezer.com/artist/4050205/top").respond(json=TOP)
    res = await client.get("/catalog/top-tracks", params={"artist": "The Weeknd", "limit": 10})
    assert [t["title"] for t in res.json()["tracks"]] == ["Blinding Lights", "Save Your Tears", "Starboy"]  # The original, not the remix.
    assert top.called
    two = await client.get("/catalog/top-tracks", params={"artist": "The Weeknd", "limit": 2})
    assert len(two.json()["tracks"]) == 2


@respx.mock
async def test_top_songs_by_deezer_id_and_switch(client):
    respx.get("https://api.deezer.com/artist/4050205/top").respond(json=TOP)
    res = await client.get("/catalog/top-tracks", params={"id": "gw_ext_ar_4050205", "artist": "The Weeknd"})
    assert res.json()["tracks"][0]["id"] == "gw_ext_dz_1"
    off = await client.get("/catalog/top-tracks", params={"artist": "The Weeknd"}, headers={"X-Cadence-Config": cfg_header(disabledModules=["deezer"])})
    assert off.status_code == 204
    respx.get("https://api.deezer.com/search/artist").respond(json={"data": []})
    assert (await client.get("/catalog/top-tracks", params={"artist": "Nobody At All"})).status_code == 204
