"""Step three: YouTube Music suggestions while typing, and tapped suggestions searching at once."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from cadence_strip import modules
from cadence_strip.app import create_app
from cadence_strip.sources.youtube import SUGGEST_URL, parse
from cadence_strip.typing_gate import TypingGate
from tests.test_step1_apple import KEY, cfg_header


def typed(*texts: str) -> list[dict]:
    return [{"searchSuggestionRenderer": {"suggestion": {"runs": [{"text": t}]}}} for t in texts]


def row(*cols: str) -> dict:
    return {"musicResponsiveListItemRenderer": {"flexColumns": [
        {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": c}]}}} for c in cols
    ]}}


def answer(*entries: dict) -> dict:
    return {"contents": [{"searchSuggestionsSectionRenderer": {"contents": list(entries)}}]}


@pytest.fixture
async def client():
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            c.app = app  # type: ignore[attr-defined]
            yield c


def test_parse_puts_plain_suggestions_first_and_names_songs_with_their_artist():
    body = answer(
        *typed("blinding lights the weeknd", "blinding lights slowed", "blinding lights lyrics", "Blinding Lights"),
        row("Blinding Lights", "Song • The Weeknd • 3.7B plays", "Blinding Lights"),
        row("The Weeknd", "120M monthly audience"),
        row("Blinding Lights (Lyrics)", "Video • 7K views", ""),
    )
    # "lyrics" is dropped, copies that differ only in case are folded, the song row repeats the first suggestion,
    # and edits come last.
    assert parse(body) == ["blinding lights the weeknd", "blinding lights", "The Weeknd", "blinding lights slowed"]


def test_parse_skips_videos_and_keeps_order():
    got = parse(answer(*typed("tum hi ho", "tum hi ho bandhu"), row("Tum Hi Ho", "Song • Arijit Singh • 1.3B plays", "Aashiqui 2"), row("Clip", "Video • 1K views", "")))
    assert got == ["tum hi ho", "tum hi ho bandhu", "Tum Hi Ho Arijit Singh"]


@respx.mock
async def test_suggestions_come_from_youtube_music_and_are_remembered(client):
    route = respx.post(SUGGEST_URL).respond(json=answer(*typed("kendrick lamar humble", "kendrick lamar")))
    first = await client.get("/catalog/suggestions", params={"q": "Kendrick La"})
    again = await client.get("/catalog/suggestions", params={"q": "kendrick la"})
    assert first.json() == {"suggestions": ["kendrick lamar humble", "kendrick lamar"]}
    assert again.json() == first.json()
    assert route.call_count == 1
    assert route.calls[0].request.content.find(b'"input":"kendrick la"') >= 0


@respx.mock
async def test_suggestions_respect_the_limit_and_the_switch(client):
    respx.post(SUGGEST_URL).respond(json=answer(*typed(*(f"song {i}" for i in range(12)))))
    assert len((await client.get("/catalog/suggestions", params={"q": "song", "limit": 4})).json()["suggestions"]) == 4
    off = await client.get("/catalog/suggestions", params={"q": "song"}, headers={"X-Cadence-Config": cfg_header(disabledModules=["youtube"])})
    assert off.status_code == 204


@respx.mock
async def test_a_failed_or_slow_suggestion_is_a_quiet_miss(client):
    respx.post(SUGGEST_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    assert (await client.get("/catalog/suggestions", params={"q": "abc"})).status_code == 204
    respx.post(SUGGEST_URL).respond(status_code=429)
    assert (await client.get("/catalog/suggestions", params={"q": "abcd"})).status_code == 204
    assert client.app.state.strip.youtube.busy  # type: ignore[attr-defined]
    assert (await client.get("/health")).json()["modules"] == {"youtube": "error"}


@respx.mock
async def test_typing_past_what_youtube_knows_keeps_the_earlier_suggestions_that_fit(client):
    respx.post(SUGGEST_URL, json__input="i wish").respond(json=answer(*typed("i wish i was", "i wish you would", "i wonder")))
    respx.post(SUGGEST_URL, json__input="i wish i").respond(json=answer())
    await client.get("/catalog/suggestions", params={"q": "i wish"})
    got = await client.get("/catalog/suggestions", params={"q": "i wish i"})
    assert got.json() == {"suggestions": ["i wish i was"]}


def test_manifest_lists_youtube_music_for_suggestions():
    m = modules.manifest()
    yt = next(x for x in m["modules"] if x["id"] == "youtube")
    assert yt["capabilities"] == ["suggestions", "playlists", "discovery"] and "suggestions" in m["capabilities"]


async def test_a_tapped_suggestion_searches_at_once_while_typing_still_waits():
    gate = TypingGate(hold=0.2)
    assert await gate.admit("kend")  # The first key of a run goes at once.
    gate.suggested(["kendrick lamar humble"])
    start = asyncio.get_running_loop().time()
    assert await gate.admit("Kendrick Lamar HUMBLE")  # Shown as a suggestion: no wait.
    assert asyncio.get_running_loop().time() - start < 0.05
    start = asyncio.get_running_loop().time()
    assert await gate.admit("kendrick lamar humble.")  # Still typing past it: waits.
    assert asyncio.get_running_loop().time() - start >= 0.19


def test_song_rows_drop_film_credits_and_keep_the_first_artist():
    got = parse(answer(row('Tum Hi Aana (From "Marjaavaan")', "Song • Payal Dev & Jubin Nautiyal • 2.6B plays", "x"),
                       row("Tum Hi ho - Slowed+Reverb", "Song • jamjam, Im Karan • 1M plays", "x")))
    assert got == ["Tum Hi Aana Payal Dev", "Tum Hi ho - Slowed+Reverb jamjam"]


@respx.mock
async def test_an_empty_answer_is_tried_once_more(client):
    route = respx.post(SUGGEST_URL).mock(side_effect=[httpx.Response(200, json=answer()), httpx.Response(200, json=answer(*typed("tum hi ho")))])
    assert (await client.get("/catalog/suggestions", params={"q": "tum hi"})).json() == {"suggestions": ["tum hi ho"]}
    assert route.call_count == 2


@respx.mock
async def test_the_visitor_id_youtube_hands_out_is_sent_back(client):
    route = respx.post(SUGGEST_URL).respond(json=answer(*typed("x one")) | {"responseContext": {"visitorData": "VISITOR1"}})
    await client.get("/catalog/suggestions", params={"q": "x"})
    await client.get("/catalog/suggestions", params={"q": "x o"})
    import json as _json
    sent = [_json.loads(c.request.content)["context"]["client"].get("visitorData") for c in route.calls]
    assert sent == [None, "VISITOR1"]
