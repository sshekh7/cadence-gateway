"""Playing any song: JioSaavn's 320 kbps copy first when it has the song, YouTube's audio otherwise."""

from __future__ import annotations

import base64
import re

import httpx
import pytest
import respx
from Crypto.Cipher import DES
from Crypto.Util.Padding import pad

from cadence_strip.app import create_app
from cadence_strip.sources import saavn as saavn_mod
from cadence_strip.sources import ytaudio
from cadence_strip.sources.saavn import media_url, pick
from cadence_strip.sources.ytaudio import MUSIC_SEARCH_URL, pick_song
from tests.test_step1_apple import KEY, cfg_header

SAAVN_FILE = bytes(range(256)) * 4000  # About 1 MB.
YT_FILE = bytes((i * 7) % 256 for i in range(5 * 1024 * 1024 + 123))  # A bit over two and a half slices.
SAAVN_CDN = "https://aac.saavncdn.com/123/abc_320.mp4"
YT_CDN = re.compile(r"https://rr1---sn-test\.googlevideo\.com/videoplayback.*")


def encrypt(url: str) -> str:
    return base64.b64encode(DES.new(b"38346591", DES.MODE_ECB).encrypt(pad(url.encode(), 8))).decode()


def saavn_row(song: str, artists: str, duration: int, *, album: str = "", url: str = "https://aac.saavncdn.com/123/abc_96.mp4") -> dict:
    return {"song": song, "primary_artists": artists, "singers": artists, "album": album or song, "duration": str(duration),
            "320kbps": "true", "encrypted_media_url": encrypt(url)}


def dz_song(rid: int, title: str, artist: str, duration: int) -> dict:
    return {"id": rid, "type": "track", "title": title, "duration": duration, "artist": {"id": 9, "name": artist},
            "album": {"id": 5, "title": title}, "contributors": [{"name": artist}]}


def ytm_page(*rows: tuple[str, str, str, str]) -> dict:
    def row(video, title, artist, length):
        return {"musicResponsiveListItemRenderer": {"playlistItemData": {"videoId": video}, "flexColumns": [
            {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": title}]}}},
            {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [
                {"text": artist, "navigationEndpoint": {"browseEndpoint": {"browseEndpointContextSupportedConfigs": {"browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ARTIST"}}}}},
                {"text": " • "}, {"text": "Album"}, {"text": " • "}, {"text": length}]}}}]}}
    return {"contents": {"tabbedSearchResultsRenderer": {"tabs": [{"tabRenderer": {"content": {"sectionListRenderer": {"contents": [
        {"musicShelfRenderer": {"contents": [row(*r) for r in rows]}}]}}}}]}}}


def cdn(data: bytes, seen: list[str] | None = None, *, refuse: int = 0):
    """A file server that honours Range, refusing the first `refuse` requests with 403 (an expired link)."""
    left = [refuse]

    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.headers.get("range", ""))
        if left[0] > 0:
            left[0] -= 1
            return httpx.Response(403)
        m = re.match(r"bytes=(\d+)-(\d*)", request.headers.get("range", ""))
        if not m:
            return httpx.Response(200, content=data, headers={"content-type": "audio/mp4"})
        start, end = int(m.group(1)), int(m.group(2)) if m.group(2) else len(data) - 1
        end = min(end, len(data) - 1)
        return httpx.Response(206, content=data[start:end + 1], headers={"content-range": f"bytes {start}-{end}/{len(data)}", "content-type": "audio/mp4"})

    return answer


@pytest.fixture
def extracted(monkeypatch):
    calls: list[str] = []
    counter = [0]

    def fake(video: str) -> dict:
        calls.append(video)
        counter[0] += 1
        url = f"https://rr1---sn-test.googlevideo.com/videoplayback?id={video}&n={counter[0]}&expire=9999999999"
        return {"formats": [
            {"format_id": "251", "url": url, "ext": "webm", "acodec": "opus", "vcodec": "none", "abr": 135, "protocol": "https"},
            {"format_id": "140", "url": url, "ext": "m4a", "acodec": "mp4a.40.2", "vcodec": "none", "abr": 129.5, "protocol": "https", "filesize": len(YT_FILE)},
            {"format_id": "18", "url": url, "ext": "mp4", "acodec": "mp4a", "vcodec": "avc1", "protocol": "https"},
        ]}

    monkeypatch.setattr(ytaudio, "_extract", fake)
    return calls


@pytest.fixture
async def client():
    app = create_app(api_key=KEY, typing_hold=0)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://strip") as c:
            c.headers["Authorization"] = f"Bearer {KEY}"
            yield c


# -- choosing the copy ------------------------------------------------------------------------------------------------


def test_the_media_link_is_decrypted_at_320():
    assert media_url(encrypt("https://aac.saavncdn.com/1/x_96.mp4"), 320) == "https://aac.saavncdn.com/1/x_320.mp4"
    assert media_url("not base64!!", 320) is None


def test_jiosaavn_takes_only_the_real_song():
    rows = [saavn_row("Blinding Lights (Nightcore)", "Nøvacore", 137), saavn_row("Blinding Lights (By The Weeknd)", "ZZang KARAOKE", 200),
            saavn_row("Blinding Lights", "Some Cover Band", 200), saavn_row("Blinding Lights", "The Weeknd", 260),
            saavn_row("Blinding Lights", "The Weeknd", 201)]
    assert pick(rows, title="Blinding Lights", artist="The Weeknd", duration=200) is rows[4]
    assert pick(rows[:4], title="Blinding Lights", artist="The Weeknd", duration=200) is None
    # Film songs list the composer and the singers; any of them is enough.
    tum = saavn_row("Tum Hi Ho", "Mithoon, Arijit Singh", 262, album="Aashiqui 2")
    assert pick([tum], title='Tum Hi Ho (From "Aashiqui 2")', artist="Arijit Singh", duration=262) is tum
    # A cover credits the original artists as its songwriters; that is not them performing it.
    cover = saavn_row("APT.", "Atlantic Lights", 165) | {"music": "Rose, Bruno Mars"}
    assert pick([cover], title="APT.", artist="ROSÉ, Bruno Mars", duration=169) is None
    # Only notes like "(From …)" may differ: a bracketed DJ edit is another version.
    lofi = saavn_row("Srivalli ( DJ A. Sen Official Lo Fi Mix )", "Sid Sriram", 223)
    real = saavn_row('Srivalli (From "Pushpa - The Rise")', "Sid Sriram", 221)
    assert pick([lofi, real], title="Srivalli", artist="Sid Sriram", duration=223) is real
    # A remix is not the original, and the other way round.
    assert pick([saavn_row("Kesariya (Remix)", "Pritam", 268)], title="Kesariya", artist="Pritam", duration=268) is None


def test_youtube_music_takes_the_song_with_the_right_length():
    rows = ytaudio.search_rows(ytm_page(("aaaaaaaaaaa", "Blinding Lights", "The Weeknd", "4:22"),
                                        ("bbbbbbbbbbb", "Blinding Lights", "Some Cover Band", "3:20"),
                                        ("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22"))
                                ["contents"]["tabbedSearchResultsRenderer"]["tabs"][0]["tabRenderer"]["content"]["sectionListRenderer"]["contents"][0]["musicShelfRenderer"]["contents"])
    assert rows[2] == {"video": "ccccccccccc", "title": "Blinding Lights", "artist": "The Weeknd", "duration": 202}
    assert pick_song(rows, title="Blinding Lights", artist="The Weeknd", duration=200) == "ccccccccccc"
    assert pick_song(rows, title="Blinding Lights", artist="Nobody", duration=200) == ""


def test_the_m4a_audio_is_chosen():
    info = {"formats": [{"url": "u1", "ext": "webm", "acodec": "opus", "vcodec": "none", "abr": 160, "protocol": "https"},
                        {"url": "u2", "ext": "m4a", "acodec": "mp4a", "vcodec": "none", "abr": 48, "protocol": "https"},
                        {"url": "u3", "ext": "m4a", "acodec": "mp4a", "vcodec": "none", "abr": 129, "protocol": "https"},
                        {"url": "u4", "ext": "m4a", "acodec": "mp4a", "vcodec": "none", "abr": 129, "protocol": "m3u8_native"}]}
    assert ytaudio.best_audio(info)["url"] == "u3"  # The iPhone app can't play WebM; HLS can't be passed on as one file.


# -- playing ----------------------------------------------------------------------------------------------------------


@respx.mock
async def test_jiosaavn_plays_first_when_it_has_the_song(client, extracted):
    respx.get("https://api.deezer.com/track/77").respond(json=dz_song(77, "Tum Hi Ho", "Arijit Singh", 262))
    respx.get(saavn_mod.API).respond(json={"results": [saavn_row("Tum Hi Ho", "Mithoon, Arijit Singh", 262)]})
    seen: list[str] = []
    respx.get(SAAVN_CDN).mock(side_effect=cdn(SAAVN_FILE, seen))
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ddddddddddd", "Tum Hi Ho", "Arijit Singh", "4:22")))
    res = await client.get("/stream/gw_ext_dz_77", headers={"Range": "bytes=1000-"})
    assert res.status_code == 206 and res.headers["content-range"] == f"bytes 1000-{len(SAAVN_FILE) - 1}/{len(SAAVN_FILE)}"
    assert res.content == SAAVN_FILE[1000:] and res.headers["content-type"] == "audio/mp4"
    assert seen == ["bytes=1000-"] and not extracted  # One request; YouTube's audio never fetched.


@respx.mock
async def test_youtube_plays_when_jiosaavn_lacks_the_song(client, extracted):
    respx.get("https://api.deezer.com/track/11").respond(json=dz_song(11, "Blinding Lights", "The Weeknd", 200))
    respx.get(saavn_mod.API).respond(json={"results": [saavn_row("Blinding Lights (Nightcore)", "Nøvacore", 137)]})
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22")))
    seen: list[str] = []
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE, seen))
    res = await client.get("/stream/gw_ext_dz_11")
    assert res.status_code == 200 and res.headers["content-length"] == str(len(YT_FILE)) and res.content == YT_FILE
    assert extracted == ["ccccccccccc"]
    assert seen == ["bytes=0-2097151", "bytes=2097152-4194303", f"bytes=4194304-{len(YT_FILE) - 1}"]  # In slices.
    # Seeking, and asking how long it is, reuse the same link.
    seek = await client.get("/stream/gw_ext_dz_11", headers={"Range": "bytes=3000000-3000099"})
    assert seek.status_code == 206 and seek.content == YT_FILE[3000000:3000100]
    head = await client.head("/stream/gw_ext_dz_11", headers={"Range": "bytes=0-"})
    assert head.status_code == 206 and head.headers["content-length"] == str(len(YT_FILE)) and head.content == b""
    assert extracted == ["ccccccccccc"]


@respx.mock
async def test_an_expired_youtube_link_is_renewed(client, extracted):
    respx.get("https://api.deezer.com/track/11").respond(json=dz_song(11, "Blinding Lights", "The Weeknd", 200))
    respx.get(saavn_mod.API).respond(json={"results": []})
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22")))
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE, refuse=1))
    res = await client.get("/stream/gw_ext_dz_11", headers={"Range": "bytes=0-99"})
    assert res.status_code == 206 and res.content == YT_FILE[:100]
    assert extracted == ["ccccccccccc", "ccccccccccc"]


@respx.mock
async def test_a_broken_jiosaavn_file_falls_back_to_youtube(client, extracted):
    respx.get("https://api.deezer.com/track/77").respond(json=dz_song(77, "Tum Hi Ho", "Arijit Singh", 262))
    respx.get(saavn_mod.API).respond(json={"results": [saavn_row("Tum Hi Ho", "Arijit Singh", 262)]})
    respx.get(SAAVN_CDN).respond(404)
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ddddddddddd", "Tum Hi Ho", "Arijit Singh", "4:22")))
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE))
    res = await client.get("/stream/gw_ext_dz_77", headers={"Range": "bytes=0-9"})
    assert res.status_code == 206 and res.content == YT_FILE[:10] and extracted == ["ddddddddddd"]


@respx.mock
async def test_switching_jiosaavn_off_goes_straight_to_youtube(client, extracted):
    respx.get("https://api.deezer.com/track/77").respond(json=dz_song(77, "Tum Hi Ho", "Arijit Singh", 262))
    saavn = respx.get(saavn_mod.API).respond(json={"results": [saavn_row("Tum Hi Ho", "Arijit Singh", 262)]})
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ddddddddddd", "Tum Hi Ho", "Arijit Singh", "4:22")))
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE))
    res = await client.get("/stream/gw_ext_dz_77", headers={"Range": "bytes=0-9", "X-Cadence-Config": cfg_header(disabledModules=["jiosaavn"])})
    assert res.status_code == 206 and not saavn.called
    off = await client.get("/stream/gw_ext_dz_77", headers={"X-Cadence-Config": cfg_header(disabledModules=["jiosaavn", "youtube"])})
    assert off.status_code == 404  # Nothing may play it: the server can try another source.


@respx.mock
async def test_a_youtube_video_plays_that_exact_video(client, extracted):
    saavn = respx.get(saavn_mod.API)
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE))
    res = await client.get("/stream/gw_ext_ytv_ohqxP8EEumo", headers={"Range": "bytes=0-9"})
    assert res.status_code == 206 and extracted == ["ohqxP8EEumo"] and not saavn.called


@respx.mock
async def test_a_playlist_song_plays_the_video_it_came_from(client, extracted):
    respx.get("https://api.deezer.com/track/11").respond(json=dz_song(11, "Blinding Lights", "The Weeknd", 200))
    respx.get(saavn_mod.API).respond(json={"results": []})
    ytm = respx.post(MUSIC_SEARCH_URL)
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE))
    strip = client._transport.app.state.strip  # type: ignore[attr-defined]
    strip.cache.set("ytv:gw_ext_dz_11", "aaaaaaaaaaa", 3600)  # What matching a YouTube playlist saves.
    strip.cache.set("ytrow:aaaaaaaaaaa", {"video": "aaaaaaaaaaa", "duration": 201}, 3600)
    res = await client.get("/stream/gw_ext_dz_11", headers={"Range": "bytes=0-9"})
    assert res.status_code == 206 and extracted == ["aaaaaaaaaaa"] and not ytm.called


@respx.mock
async def test_a_music_video_with_an_intro_is_not_played_for_the_song(client, extracted):
    respx.get("https://api.deezer.com/track/11").respond(json=dz_song(11, "Blinding Lights", "The Weeknd", 200))
    respx.get(saavn_mod.API).respond(json={"results": []})
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page(("ccccccccccc", "Blinding Lights", "The Weeknd", "3:22")))
    respx.get(YT_CDN).mock(side_effect=cdn(YT_FILE))
    strip = client._transport.app.state.strip  # type: ignore[attr-defined]
    strip.cache.set("ytv:gw_ext_dz_11", "4NRXx6U8ABQ", 3600)
    strip.cache.set("ytrow:4NRXx6U8ABQ", {"video": "4NRXx6U8ABQ", "duration": 263}, 3600)  # The 4:23 music video.
    await client.get("/stream/gw_ext_dz_11", headers={"Range": "bytes=0-9"})
    assert extracted == ["ccccccccccc"]  # The 3:20 song from YouTube Music instead.


@respx.mock
async def test_a_song_no_one_has_is_a_miss(client, extracted):
    respx.get("https://api.deezer.com/track/12").respond(json=dz_song(12, "Unreleased Demo", "Nobody", 100))
    respx.get(saavn_mod.API).respond(json={"results": []})
    respx.post(MUSIC_SEARCH_URL).respond(json=ytm_page())
    assert (await client.get("/stream/gw_ext_dz_12")).status_code == 404
    assert (await client.get("/stream/gw_ext_al_5")).status_code == 404  # An album is not a song.
    assert not extracted
