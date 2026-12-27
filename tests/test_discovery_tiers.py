"""Verification of the 4 cascading Subsonic Discovery Tiers in Cadence Smart Gateway:
Tier 1: getSimilarSongs2.view (Acoustic Song Similarity / YouTube Automix / Deezer Radio)
Tier 2: getArtistInfo2.view + getTopSongs.view (Similar Artist Top Songs)
Tier 3: getRandomSongs.view?genre={seed.genre} (Genre Radio)
Tier 4: getRandomSongs.view (Library Random Fill)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app


def test_discovery_tiers_cascade(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)

    def external_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        # 1. YouTube Music Automix
        if "music.youtube.com/youtubei/v1/next" in url:
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "singleColumnMusicWatchNextResultsRenderer": {
                            "tabbedRenderer": {
                                "watchNextTabbedResultsRenderer": {
                                    "tabs": [
                                        {
                                            "tabRenderer": {
                                                "content": {
                                                    "musicQueueRenderer": {
                                                        "content": {
                                                            "playlistPanelRenderer": {
                                                                "contents": [
                                                                    {
                                                                        "playlistPanelVideoRenderer": {
                                                                            "videoId": "sim_vid_1",
                                                                            "title": {"runs": [{"text": "Similar Song 1"}]},
                                                                            "longBylineText": {"runs": [{"text": "Artist A"}]},
                                                                            "lengthText": {"runs": [{"text": "3:45"}]},
                                                                            "thumbnail": {"thumbnails": [{"url": "https://img.test/1.jpg"}]},
                                                                        }
                                                                    },
                                                                    {
                                                                        "playlistPanelVideoRenderer": {
                                                                            "videoId": "sim_vid_2",
                                                                            "title": {"runs": [{"text": "Similar Song 2"}]},
                                                                            "longBylineText": {"runs": [{"text": "Artist B"}]},
                                                                            "lengthText": {"runs": [{"text": "4:12"}]},
                                                                            "thumbnail": {"thumbnails": [{"url": "https://img.test/2.jpg"}]},
                                                                        }
                                                                    },
                                                                ]
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                },
            )

        # 2. YouTube Music Search for track resolution
        if "music.youtube.com/youtubei/v1/search" in url:
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "tabbedSearchResultsRenderer": {
                            "tabs": [
                                {
                                    "tabRenderer": {
                                        "content": {
                                            "sectionListRenderer": {
                                                "contents": [
                                                    {
                                                        "musicShelfRenderer": {
                                                            "contents": [
                                                                {
                                                                    "musicResponsiveListItemRenderer": {
                                                                        "playlistItemData": {"videoId": "resolved_ytm_vid"},
                                                                        "flexColumns": [
                                                                            {"musicResponsiveListItemFlexColumnRenderer": {"title": {"runs": [{"text": "Apple Track"}]}}},
                                                                            {"musicResponsiveListItemFlexColumnRenderer": {"title": {"runs": [{"text": "Apple Artist"}]}}},
                                                                        ],
                                                                    }
                                                                }
                                                            ]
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

        # 3. iTunes Apple Music Lookups
        if "itunes.apple.com/lookup" in url:
            if "id=99001" in url:
                # Apple artist lookup
                return httpx.Response(
                    200,
                    json={
                        "resultCount": 1,
                        "results": [
                            {"wrapperType": "artist", "artistName": "Resolved Apple Artist", "artistId": 99001, "primaryGenreName": "Pop"}
                        ],
                    },
                )
            if "id=55001" in url:
                # Apple track lookup
                return httpx.Response(
                    200,
                    json={
                        "resultCount": 1,
                        "results": [
                            {
                                "wrapperType": "track",
                                "trackId": 55001,
                                "trackName": "Apple Track",
                                "artistName": "Apple Artist",
                                "collectionName": "Apple Album",
                                "collectionId": 66001,
                                "artistId": 99001,
                                "trackTimeMillis": 210000,
                                "primaryGenreName": "Pop",
                                "artworkUrl100": "https://img.test/art100.jpg",
                            }
                        ],
                    },
                )

        # 4. Deezer Search & Radio
        if "api.deezer.com/search/artist" in url:
            return httpx.Response(
                200,
                json={"data": [{"id": 7701, "name": "Deezer Matched Artist", "picture_xl": "https://img.test/dz_artist.jpg"}]},
            )
        if "api.deezer.com/artist/7701/related" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 8801, "name": "Similar Artist One", "picture_xl": "https://img.test/sim1.jpg"},
                        {"id": 8802, "name": "Similar Artist Two", "picture_xl": "https://img.test/sim2.jpg"},
                    ]
                },
            )
        if "api.deezer.com/artist/7701/top" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 1101, "title": "Top Track 1", "duration": 200, "artist": {"id": 7701, "name": "Deezer Matched Artist"}},
                        {"id": 1102, "title": "Top Track 2", "duration": 210, "artist": {"id": 7701, "name": "Deezer Matched Artist"}},
                    ]
                },
            )
        if "api.deezer.com/artist/7701/radio" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 1201, "title": "Radio Track 1", "duration": 200, "artist": {"id": 7701, "name": "Deezer Matched Artist"}},
                        {"id": 1202, "title": "Radio Track 2", "duration": 210, "artist": {"id": 8802, "name": "Similar Artist Two"}},
                    ]
                },
            )
        if "api.deezer.com/search/track" in url:
            if "genre" in url or "Electro" in url:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 3301, "title": "Electro Hit 1", "duration": 220, "artist": {"id": 12, "name": "Electro Star"}, "album": {"title": "Electro Vol 1"}},
                            {"id": 3302, "title": "Electro Hit 2", "duration": 240, "artist": {"id": 13, "name": "Synth Master"}, "album": {"title": "Electro Vol 2"}},
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 1101, "title": "Top Track 1", "duration": 200, "artist": {"id": 7701, "name": "Deezer Matched Artist"}}
                    ]
                },
            )

        return httpx.Response(200, json={"data": [], "contents": []})

    with TestClient(app) as client:
        rt = app.state.runtime

        async def _swap():
            await rt.catalog.close()
            mock_http = httpx.AsyncClient(transport=httpx.MockTransport(external_transport), follow_redirects=True)
            rt.catalog._http = mock_http
            rt.catalog.providers.http = mock_http
            rt.streaming._http = mock_http
            rt.streaming.ytmusic.http = mock_http

        asyncio.run(_swap())

        # Mock Navidrome proxy responses
        async def mock_proxy_query(path: str, *, params=None, headers=None):
            if "getSong" in path:
                return {
                    "subsonic-response": {
                        "song": {
                            "id": "local-s-1",
                            "title": "Local Song",
                            "artist": "Local Artist",
                            "album": "Local Album",
                        }
                    }
                }
            if "getArtist" in path:
                return {
                    "subsonic-response": {
                        "artist": {
                            "id": "local-ar-1",
                            "name": "Local Nav Artist",
                        }
                    }
                }
            if "getRandomSongs" in path:
                return {"subsonic-response": {"randomSongs": {"song": []}}}
            return None

        rt.proxy.query_json = mock_proxy_query  # type: ignore[method-assign]

        # -------------------------------------------------------------
        # TIER 1: getSimilarSongs2 (Acoustic Song Similarity)
        # -------------------------------------------------------------
        # 1A: With ext_ytv seed
        res1 = client.get("/rest/getSimilarSongs2.view?id=ext_ytv_seed123&count=10&f=json")
        assert res1.status_code == 200
        sim1 = res1.json()["subsonic-response"]["similarSongs2"]["song"]
        assert len(sim1) == 2
        assert sim1[0]["id"] == "ext_ytv_sim_vid_1"
        assert sim1[0]["title"] == "Similar Song 1"

        # 1B: With Apple track ext_it_55001 seed (resolves via Automix or Deezer Radio fallback)
        res2 = client.get("/rest/getSimilarSongs2.view?id=ext_it_55001&count=10&f=json")
        assert res2.status_code == 200
        sim2 = res2.json()["subsonic-response"]["similarSongs2"]["song"]
        assert len(sim2) >= 2
        assert sim2[0]["id"] in ("ext_ytv_sim_vid_1", "ext_dz_1201")

        # 1C: With Local Navidrome track seed (resolves via proxy + Automix or Deezer Radio fallback)
        res3 = client.get("/rest/getSimilarSongs2.view?id=local-s-1&count=10&f=json")
        assert res3.status_code == 200
        sim3 = res3.json()["subsonic-response"]["similarSongs2"]["song"]
        assert len(sim3) >= 2
        assert sim3[0]["id"] in ("ext_ytv_sim_vid_1", "ext_dz_1201")

        # -------------------------------------------------------------
        # TIER 2: getArtistInfo2 + getTopSongs (Similar Artist Top Tracks)
        # -------------------------------------------------------------
        # 2A: getArtistInfo2 with Apple Music artist ID ext_ar_99001
        res_info = client.get("/rest/getArtistInfo2.view?id=ext_ar_99001&f=json")
        assert res_info.status_code == 200
        info = res_info.json()["subsonic-response"]["artistInfo2"]
        assert len(info["similarArtist"]) == 2
        assert info["similarArtist"][0]["name"] == "Similar Artist One"
        assert info["similarArtist"][0]["id"] == "ext_ar_8801"

        # 2B: getTopSongs with artist name
        res_top = client.get("/rest/getTopSongs.view?artist=Deezer%20Matched%20Artist&count=5&f=json")
        assert res_top.status_code == 200
        top = res_top.json()["subsonic-response"]["topSongs"]["song"]
        assert len(top) == 2
        assert top[0]["title"] == "Top Track 1"

        # -------------------------------------------------------------
        # TIER 3: getRandomSongs?genre={genre} (Genre Radio)
        # -------------------------------------------------------------
        res_genre = client.get("/rest/getRandomSongs.view?genre=Electro&size=5&f=json")
        assert res_genre.status_code == 200
        genre_songs = res_genre.json()["subsonic-response"]["randomSongs"]["song"]
        assert len(genre_songs) == 2
        assert {s["title"] for s in genre_songs} == {"Electro Hit 1", "Electro Hit 2"}

        # -------------------------------------------------------------
        # TIER 4: getRandomSongs (Library Random Fill)
        # -------------------------------------------------------------
        # Seed a virtual track in metadata
        rt.metadata.tracks["ext_test_fill"] = {
            "id": "ext_test_fill",
            "title": "Fill Song",
            "artist": "Fill Artist",
            "album": "Fill Album",
            "duration": 180,
            "format": "mp3",
        }
        res_fill = client.get("/rest/getRandomSongs.view?size=5&f=json")
        assert res_fill.status_code == 200
        fill_songs = res_fill.json()["subsonic-response"]["randomSongs"]["song"]
        assert len(fill_songs) >= 1


def test_random_songs_prioritizes_local_and_blends_discovery(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)

    def external_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music.youtube.com/youtubei/v1/next" in url:
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "singleColumnMusicWatchNextResultsRenderer": {
                            "tabbedRenderer": {
                                "watchNextTabbedResultsRenderer": {
                                    "tabs": [
                                        {
                                            "tabRenderer": {
                                                "content": {
                                                    "musicQueueRenderer": {
                                                        "content": {
                                                            "playlistPanelRenderer": {
                                                                "contents": [
                                                                    {
                                                                        "playlistPanelVideoRenderer": {
                                                                            "videoId": "disc_vid_1",
                                                                            "title": {"runs": [{"text": "Discovered Track 1"}]},
                                                                            "longBylineText": {"runs": [{"text": "Discovered Artist"}]},
                                                                            "lengthText": {"runs": [{"text": "3:30"}]},
                                                                            "thumbnail": {"thumbnails": [{"url": "https://img.test/d1.jpg"}]},
                                                                        }
                                                                    }
                                                                ]
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        if "api.deezer.com/search/artist" in url:
            return httpx.Response(200, json={"data": [{"id": 555, "name": "Fav Artist"}]})
        if "api.deezer.com/artist/555/radio" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 901, "title": "Radio Discovery 1", "duration": 210, "artist": {"id": 555, "name": "Fav Artist"}},
                        {"id": 902, "title": "Radio Discovery 2", "duration": 195, "artist": {"id": 556, "name": "Other Artist"}},
                    ]
                },
            )
        return httpx.Response(200, json={"data": [], "contents": []})

    with TestClient(app) as client:
        rt = app.state.runtime

        async def _swap():
            await rt.catalog.close()
            mock_http = httpx.AsyncClient(transport=httpx.MockTransport(external_transport), follow_redirects=True)
            rt.catalog._http = mock_http
            rt.catalog.providers.http = mock_http
            rt.streaming._http = mock_http
            rt.streaming.ytmusic.http = mock_http

        asyncio.run(_swap())

        local_songs_db = [
            {"id": "loc-star-1", "title": "Starred Masterpiece", "artist": "Fav Artist", "starred": "2026-01-01T00:00:00Z", "playCount": 50, "duration": 220},
            {"id": "loc-played-1", "title": "Frequently Played", "artist": "Cool Artist", "playCount": 30, "duration": 200},
            {"id": "loc-skit-1", "title": "Intro Skit", "artist": "Fav Artist", "duration": 15},
            {"id": "loc-unplayed-1", "title": "Obscure Deep Cut", "artist": "Another Artist", "playCount": 0, "duration": 240},
        ]

        async def mock_proxy_query(path: str, *, params=None, headers=None):
            if "getRandomSongs" in path:
                return {"subsonic-response": {"randomSongs": {"song": local_songs_db}}}
            if "getStarred2" in path:
                return {
                    "subsonic-response": {
                        "starred2": {
                            "song": [{"id": "loc-star-1", "title": "Starred Masterpiece", "artist": "Fav Artist"}],
                            "artist": [{"id": "ar-fav", "name": "Fav Artist"}],
                        }
                    }
                }
            return None

        rt.proxy.query_json = mock_proxy_query  # type: ignore[method-assign]

        res = client.get("/rest/getRandomSongs.view?size=4&f=json")
        assert res.status_code == 200
        songs = res.json()["subsonic-response"]["randomSongs"]["song"]
        assert len(songs) == 4

        song_ids = [s["id"] for s in songs]
        # Starred / highly-played local song must be present in the prioritized result
        assert "loc-star-1" in song_ids
        # Intro skit (<45s) must be heavily penalized and not displace good tracks
        assert "loc-skit-1" not in song_ids
        # Blended discovery tracks must be present
        has_discovery = any(s["id"].startswith("ext_") for s in songs)
        assert has_discovery is True


def test_random_songs_pure_local_when_cloud_feed_disabled(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)

    with TestClient(app) as client:
        rt = app.state.runtime
        rt.config.feed.blend_cloud_albums = False

        local_songs_db = [
            {"id": "loc-1", "title": "Song One", "artist": "Artist A", "playCount": 10, "duration": 200},
            {"id": "loc-2", "title": "Song Two", "artist": "Artist B", "playCount": 5, "duration": 210},
            {"id": "loc-3", "title": "Song Three", "artist": "Artist C", "playCount": 2, "duration": 190},
        ]

        async def mock_proxy_query(path: str, *, params=None, headers=None):
            if "getRandomSongs" in path:
                return {"subsonic-response": {"randomSongs": {"song": local_songs_db}}}
            if "getStarred2" in path:
                return {"subsonic-response": {"starred2": {"song": [], "artist": []}}}
            return None

        rt.proxy.query_json = mock_proxy_query  # type: ignore[method-assign]

        res = client.get("/rest/getRandomSongs.view?size=3&f=json")
        assert res.status_code == 200
        songs = res.json()["subsonic-response"]["randomSongs"]["song"]
        assert len(songs) == 3
        # All returned songs must be 100% local (no ext_* tracks)
        assert all(not s["id"].startswith("ext_") for s in songs)
