"""YouTube's video results as an album in search, for listening to any video."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from cadence_strip.app import create_app
from cadence_strip.sources.youtube import SEARCH_URL, results_id, results_query, video_rows
from tests.test_step1_apple import KEY, cfg_header
from tests.test_step2_deezer_blend import AFTER_HOURS, WEEKND, mock_apple, mock_deezer


def video(vid: str, title: str, channel: str, length: str | None = "3:24", live: bool = False) -> dict:
    v: dict = {"videoId": vid, "title": {"runs": [{"text": title}]}, "ownerText": {"runs": [{"text": channel}]}}
    if length:
        v["lengthText"] = {"simpleText": length}
    if live:
        v["badges"] = [{"metadataBadgeRenderer": {"style": "BADGE_STYLE_TYPE_LIVE_NOW"}}]
    return {"videoRenderer": v}


def page(*videos: dict) -> dict:
    return {"contents": {"twoColumnSearchResultsRenderer": {"primaryContents": {"sectionListRenderer": {"contents": [
        {"itemSectionRenderer": {"contents": list(videos)}}]}}}}}


@pytest.fixture
async def client():
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            yield c


def test_the_id_carries_the_search():
    assert results_query(results_id("  Blinding   Lights ")) == "Blinding Lights"
    assert results_query("gw_yt_q_!!!") == ""


def test_live_streams_and_short_clips_are_left_out():
    rows = video_rows(page(video("aaaaaaaaaaa", "Song", "Chan"), video("bbbbbbbbbbb", "Radio", "Chan", None, live=True),
                           video("ccccccccccc", "Short", "Chan", "0:30"), video("aaaaaaaaaaa", "Song", "Chan")),
                      album_id="gw_yt_q_x", album="YouTube: x")
    assert [r["video"] for r in rows] == ["aaaaaaaaaaa"]


@respx.mock
async def test_search_shows_the_card_after_the_best_album_without_asking_youtube(client):
    mock_deezer(albums=[AFTER_HOURS | {"artist": WEEKND, "record_type": "album"}, {"id": 2, "title": "Hurry Up Tomorrow", "artist": WEEKND, "type": "album", "record_type": "album"}])
    mock_apple()
    yt = respx.post(SEARCH_URL)
    body = (await client.get("/catalog/search", params={"q": "the weeknd"})).json()
    assert [a["id"] for a in body["albums"]][:2] == ["gw_ext_al_137217782", results_id("the weeknd")]
    assert body["albums"][1]["name"] == "YouTube: the weeknd" and body["albums"][1]["artist"] == "YouTube"
    assert not yt.called  # Nothing fetched until it is opened.
    off = (await client.get("/catalog/search", params={"q": "the weeknd"}, headers={"X-Cadence-Config": cfg_header(youtubeResults=False)})).json()
    assert all(not a["id"].startswith("gw_yt_q_") for a in off["albums"])


@respx.mock
async def test_opening_the_card_lists_the_videos(client):
    route = respx.post(SEARCH_URL).respond(json=page(video("4NRXx6U8ABQ", "The Weeknd - Blinding Lights (Official Video)", "The Weeknd", "4:23"),
                                                     video("ohqxP8EEumo", "iPhone Review", "Marques Brownlee", "16:36")))
    card = results_id("blinding lights")
    album = (await client.get(f"/catalog/items/{card}", headers={"X-Cadence-Config": cfg_header(youtubeCountry="IN")})).json()
    assert json.loads(route.calls[0].request.content)["query"] == "blinding lights"
    assert json.loads(route.calls[0].request.content)["context"]["client"]["gl"] == "IN"
    assert album["name"] == "YouTube: blinding lights" and album["songCount"] == 2 and album["duration"] == 263 + 996
    first = album["tracks"][0]
    assert first == {"id": "gw_ext_ytv_4NRXx6U8ABQ", "albumId": card, "title": "The Weeknd - Blinding Lights (Official Video)",
                     "artist": "The Weeknd", "album": "YouTube: blinding lights", "duration": 263, "suffix": "m4a",
                     "contentType": "audio/mp4", "coverArt": "gw_ext_ytv_4NRXx6U8ABQ"}  # No artist page for a channel.
    assert (await client.get("/catalog/items/gw_ext_ytv_ohqxP8EEumo")).json()["artist"] == "Marques Brownlee"
    still = respx.get("https://i.ytimg.com/vi/4NRXx6U8ABQ/hqdefault.jpg").respond(content=b"jpg", headers={"content-type": "image/jpeg"})
    assert (await client.get(f"/cover/{card}", headers={"X-Cadence-Config": cfg_header(youtubeCountry="IN")})).content == b"jpg" and still.called
    assert route.call_count == 1  # The cover reused the search.


@respx.mock
async def test_the_card_still_shows_when_nothing_else_is_found(client):
    mock_deezer()
    mock_apple()
    body = (await client.get("/catalog/search", params={"q": "mkbhd iphone review"})).json()
    assert [a["id"] for a in body["albums"]] == [results_id("mkbhd iphone review")]
