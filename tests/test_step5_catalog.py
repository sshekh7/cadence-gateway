"""Step 5 verification: catalog search blending, artwork proxy, lyrics, and P1 precache hooks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.catalog.blending import build_blended_search_results, score_apple_song
from cadence_gateway.catalog.lyrics import parse_lrc_lines
from cadence_gateway.catalog.providers import extract_youtube_video_id
from cadence_gateway.store.metadata import MetadataStore


def test_youtube_url_extraction_and_lrc_parser() -> None:
    assert extract_youtube_video_id("https://youtu.be/6B224XDJw6g?si=abc") == "6B224XDJw6g"
    assert extract_youtube_video_id("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD1") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://www.youtube.com/shorts/abcDEF12345") == "abcDEF12345"
    assert extract_youtube_video_id("normal search terms") is None

    synced, lines = parse_lrc_lines("[00:12.50] Hello world\n[01:05.00] Line two", None)
    assert synced is True
    assert lines == [
        {"start": 12500, "value": "Hello world"},
        {"start": 65000, "value": "Line two"},
    ]

    plain_synced, plain_lines = parse_lrc_lines(None, "First\nSecond")
    assert plain_synced is False
    assert plain_lines == [{"value": "First"}, {"value": "Second"}]


def test_blended_search_ranking_and_deduplication(tmp_path: Path) -> None:
    metadata = MetadataStore(tmp_path / "meta.json")
    master = {
        "trackId": 1001,
        "collectionId": 2001,
        "artistId": 3001,
        "trackName": "Blinding Lights",
        "artistName": "The Weeknd",
        "collectionName": "After Hours",
        "trackTimeMillis": 200000,
        "primaryGenreName": "Pop",
        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/x/100x100bb.jpg",
    }
    remix = {
        "trackId": 1002,
        "collectionId": 2002,
        "artistId": 3001,
        "trackName": "Blinding Lights (Club Remix)",
        "artistName": "The Weeknd",
        "collectionName": "Remixes",
        "trackTimeMillis": 240000,
        "primaryGenreName": "Pop",
        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/x/100x100bb.jpg",
    }
    karaoke = {
        "trackId": 1003,
        "collectionId": 2003,
        "artistId": 3009,
        "trackName": "Blinding Lights (Karaoke)",
        "artistName": "Karaoke Kings",
        "collectionName": "Karaoke Hits",
        "trackTimeMillis": 200000,
        "primaryGenreName": "Pop",
        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/x/100x100bb.jpg",
    }

    dz_map = {"the weeknd:::blinding lights": {"id": 999, "rank": 950000}}
    assert score_apple_song(master, "Blinding Lights", dz_map) > score_apple_song(remix, "Blinding Lights", dz_map)
    assert score_apple_song(remix, "Blinding Lights", dz_map) > score_apple_song(karaoke, "Blinding Lights", dz_map)

    local_songs = [{"id": "local-1", "title": "Blinding Lights", "artist": "The Weeknd", "album": "After Hours"}]
    songs, albums, artists, _ = build_blended_search_results(
        canonical_query="Blinding Lights",
        local_songs=local_songs,
        local_albums=[],
        local_artists=[{"id": "local-ar-1", "name": "The Weeknd"}],
        apple_songs=[remix, karaoke, master],
        apple_albums=[],
        dz_tracks=[],
        dz_albums=[],
        dz_artists=[{"id": 55, "name": "The Weeknd", "picture_xl": "https://cdn.example/weeknd.jpg"}],
        yt_videos=[{"videoId": "4NRXx6U8ABQ", "title": "The Weeknd - Blinding Lights (Official Video)", "channel": "TheWeekndVEVO", "channelId": "ch1", "durSec": 262, "thumb": "https://i.ytimg.com/vi/4NRXx6U8ABQ/hqdefault.jpg"}],
        direct_track=None,
        metadata=metadata,
    )

    # Local copy deduplicates Apple exact match "The Weeknd:::Blinding Lights"
    titles = [s["title"] for s in songs]
    assert titles.count("Blinding Lights") == 1
    assert songs[0]["id"] == "local-1"
    # Local artist received missing portrait from Deezer artist match
    assert artists[0]["coverArt"] == "ext_cov_ar_55"
    # YouTube album appears first with cleaned title
    assert albums[0]["id"].startswith("ext_yt_al_")
    assert metadata.tracks["ext_ytv_4NRXx6U8ABQ"]["title"] == "Blinding Lights"
    assert metadata.tracks["ext_ytv_4NRXx6U8ABQ"]["artist"] == "The Weeknd"


def test_catalog_search_album_precache_cover_and_lyrics_routes(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    fetched_cover_urls: list[str] = []

    def external_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "itunes.apple.com/search" in url:
            if "entity=song" in url:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "trackId": 5001,
                                "collectionId": 6001,
                                "artistId": 7001,
                                "trackName": "Starboy",
                                "artistName": "The Weeknd",
                                "collectionName": "Starboy",
                                "trackTimeMillis": 230000,
                                "primaryGenreName": "Pop",
                                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "collectionId": 6001,
                            "artistId": 7001,
                            "collectionName": "Starboy",
                            "artistName": "The Weeknd",
                            "trackCount": 18,
                            "releaseDate": "2016-11-25T08:00:00Z",
                            "primaryGenreName": "Pop",
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                        }
                    ]
                },
            )
        if "api.deezer.com/album/8001/tracks" in url:
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "data": [
                        {"id": 9101, "title": "Intro", "duration": 150, "track_position": 1, "artist": {"id": 11, "name": "Daft Punk"}},
                        {"id": 9102, "title": "Aerodynamic", "duration": 212, "track_position": 2, "artist": {"id": 11, "name": "Daft Punk"}},
                    ],
                },
            )
        if "api.deezer.com/album/8001" in url:
            return httpx.Response(
                200,
                json={
                    "id": 8001,
                    "title": "Discovery",
                    "release_date": "2001-03-12",
                    "cover_xl": "https://cdn.deezer.local/discovery.jpg",
                    "artist": {"id": 11, "name": "Daft Punk"},
                    "genres": {"data": [{"name": "Electro"}]},
                },
            )
        if "api.deezer.com/search" in url or "api.deezer.com/search/" in url:
            return httpx.Response(200, json={"data": []})
        if "music.youtube.com/youtubei/v1/music/get_search_suggestions" in url:
            return httpx.Response(200, json={"contents": []})
        if "www.youtube.com/youtubei/v1/search" in url:
            return httpx.Response(200, json={"contents": {}})
        if "music.youtube.com/youtubei/v1/browse" in url:
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "singleColumnBrowseResultsRenderer": {
                            "tabs": [
                                {
                                    "tabRenderer": {
                                        "content": {
                                            "sectionListRenderer": {
                                                "contents": [
                                                    {
                                                        "musicCarouselShelfRenderer": {
                                                            "header": {
                                                                "musicCarouselShelfBasicHeaderRenderer": {
                                                                    "title": {"runs": [{"text": "New albums & singles"}]}
                                                                }
                                                            },
                                                            "contents": [
                                                                {
                                                                    "musicTwoRowItemRenderer": {
                                                                        "title": {"runs": [{"text": "Cloud LP"}]},
                                                                        "subtitle": {"runs": [{"text": "Album • Cloud Artist"}]},
                                                                        "navigationEndpoint": {"browseEndpoint": {"browseId": "MPREb_abc123"}},
                                                                    }
                                                                }
                                                            ],
                                                        }
                                                    }
                                                ]
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    }
                },
            )
        if "lrclib.net/api/get" in url:
            return httpx.Response(
                200,
                json={
                    "syncedLyrics": "[00:10.00] I'm tryna put you in the worst mood\n[00:14.25] P1 cleaner than your church shoes",
                    "plainLyrics": "I'm tryna put you in the worst mood\nP1 cleaner than your church shoes",
                },
            )
        if "mzstatic.com" in url or "cdn.deezer.local" in url:
            fetched_cover_urls.append(url)
            return httpx.Response(200, content=fake_jpeg, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(404, json={})

    with TestClient(app) as client:
        rt = app.state.runtime

        async def _swap_clients() -> None:
            await rt.catalog.close()
            mock_http = httpx.AsyncClient(transport=httpx.MockTransport(external_transport), follow_redirects=True)
            rt.catalog._http = mock_http
            rt.catalog.providers.http = mock_http
            rt.catalog.artwork.http = mock_http
            rt.catalog.lyrics.http = mock_http

        asyncio.run(_swap_clients())

        # Local Navidrome query mock (empty local library) + forward mock
        async def fake_query_json(path: str, *, params=None, headers=None):
            if "getAlbumList" in path:
                return {"subsonic-response": {"albumList2": {"album": [{"id": "loc-al-1", "name": "Local Album"}]}}}
            return None

        async def fake_forward(request):
            return httpx.Response(200, json={"subsonic-response": {"status": "ok", "albumList2": {"album": [{"id": "loc-al-1"}]}}}).status_code and __import__("fastapi").Response(
                content='{"subsonic-response":{"status":"ok","albumList2":{"album":[{"id":"loc-al-1","name":"Local Only"}]}}}',
                media_type="application/json",
            )

        rt.proxy.query_json = fake_query_json  # type: ignore[method-assign]
        rt.proxy.forward = fake_forward  # type: ignore[method-assign]

        # Stub background warming so search3 doesn't hit live JioSaavn/YouTube during test
        warmed_ids: list[str] = []

        async def fake_warm(track_id: str, *, head_bytes=None) -> bool:
            warmed_ids.append(track_id)
            return True

        rt.streaming.warm_track_head = fake_warm  # type: ignore[method-assign]

        # 1. Search3 blends Apple song + creates ext_it_5001
        res_search = client.get("/rest/search3.view?query=Starboy&f=json")
        assert res_search.status_code == 200
        sr3 = res_search.json()["subsonic-response"]["searchResult3"]
        assert sr3["song"][0]["id"] == "ext_it_5001"
        assert sr3["album"][0]["id"] == "ext_it_al_6001"

        # 2. Cover art scales size and caches to disk so second request makes zero HTTP calls
        cov1 = client.get("/rest/getCoverArt.view?id=ext_cov_it_6001&size=300")
        assert cov1.status_code == 200
        assert cov1.content == fake_jpeg
        assert cov1.headers.get("content-type") == "image/jpeg"
        assert any("300x300bb.jpg" in u for u in fetched_cover_urls)

        count_before = len(fetched_cover_urls)
        cov2 = client.get("/rest/getCoverArt.view?id=ext_cov_it_6001&size=300")
        assert cov2.status_code == 200 and cov2.content == fake_jpeg
        assert len(fetched_cover_urls) == count_before  # disk hit!

        # 3. Synced lyrics via LRCLIB (JSON & XML)
        lyr = client.get("/rest/getLyricsBySongId.view?id=ext_it_5001&f=json")
        assert lyr.status_code == 200
        sl = lyr.json()["subsonic-response"]["lyricsList"]["structuredLyrics"][0]
        assert sl["synced"] is True
        assert sl["line"][0] == {"start": 10000, "value": "I'm tryna put you in the worst mood"}

        lyr_xml = client.get("/rest/getLyricsBySongId.view?id=ext_it_5001&f=xml")
        assert lyr_xml.status_code == 200
        assert b"<structuredLyrics" in lyr_xml.content

        # 4. getAlbum.view loads Deezer tracklist + enqueues P1 pre-warming
        alb = client.get("/rest/getAlbum.view?id=ext_al_8001&f=json")
        assert alb.status_code == 200
        alb_data = alb.json()["subsonic-response"]["album"]
        assert len(alb_data["song"]) == 2
        assert alb_data["genre"] == "Electro"
        assert rt.precache.stats["p1Queued"] >= 2

        # 5. Home Feed toggle: blend_cloud_albums True merges YouTube Explore albums, False stays Local-Only
        feed_blended = client.get("/rest/getAlbumList2.view?type=newest&f=json").json()["subsonic-response"]["albumList2"]["album"]
        assert len(feed_blended) == 2
        assert feed_blended[1]["id"] == "ext_yt_al_MPREb_abc123"

        rt.config.feed.blend_cloud_albums = False
        feed_local_only = client.get("/rest/getAlbumList2.view?type=newest&f=json").json()["subsonic-response"]["albumList2"]["album"]
        assert [a["name"] for a in feed_local_only] == ["Local Only"]
