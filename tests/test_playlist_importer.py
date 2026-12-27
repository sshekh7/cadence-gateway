"""Unit and integration tests for the Universal Playlist Importer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.catalog.importer import (
    PlaylistImporter,
    RawImportedPlaylist,
    RawImportedTrack,
    clean_video_clutter,
)
from cadence_gateway.subsonic.proxy import NavidromeProxy


def test_clean_video_clutter() -> None:
    assert clean_video_clutter("Song Name (Official Video)") == "Song Name"
    assert clean_video_clutter("Artist - Title (Lyric Video) [HD]") == "Artist - Title"
    assert clean_video_clutter("Track 1 - official music video") == "Track 1"
    assert clean_video_clutter("Plain Title") == "Plain Title"


def test_url_parser_detection() -> None:
    importer = PlaylistImporter()

    # Spotify
    sp1 = importer.parse_input("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
    assert sp1["provider"] == "spotify"
    assert sp1["type"] == "playlist"
    assert sp1["id"] == "37i9dQZF1DXcBWIGoYBM5M"

    sp2 = importer.parse_input("spotify:album:12345abcdef")
    assert sp2["provider"] == "spotify"
    assert sp2["type"] == "album"
    assert sp2["id"] == "12345abcdef"

    # Apple Music
    am = importer.parse_input("https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd41149aaacabb233eb5eb")
    assert am["provider"] == "apple_music"
    assert am["region"] == "us"
    assert am["id"] == "pl.f4d106fed2bd41149aaacabb233eb5eb"

    # Deezer
    dz = importer.parse_input("https://www.deezer.com/playlist/908622995")
    assert dz["provider"] == "deezer"
    assert dz["type"] == "playlist"
    assert dz["id"] == "908622995"

    # Tidal
    td = importer.parse_input("https://tidal.com/browse/playlist/36ea71a8-445e-41a4-82ab-6628c581535d")
    assert td["provider"] == "tidal"
    assert td["type"] == "playlist"
    assert td["id"] == "36ea71a8-445e-41a4-82ab-6628c581535d"

    # YouTube Music
    yt = importer.parse_input("https://music.youtube.com/playlist?list=PL4fGSIFgk54A8mQp4K1cT_7mPjVjM5q9x")
    assert yt["provider"] == "youtube"
    assert yt["id"] == "PL4fGSIFgk54A8mQp4K1cT_7mPjVjM5q9x"

    # Text / M3U
    m3u = importer.parse_input("#EXTM3U\n#EXTINF:180,Artist - Song\nfile.mp3")
    assert m3u["provider"] == "text_m3u"


def test_m3u_and_csv_extraction() -> None:
    importer = PlaylistImporter()

    m3u_text = "#EXTM3U\n#EXTINF:210,Daft Punk - One More Time\n#EXTINF:195,Justice - D.A.N.C.E.\n"
    res = importer.extract_text_or_m3u(m3u_text, default_name="French Touch")
    assert res.title == "French Touch"
    assert len(res.tracks) == 2
    assert res.tracks[0].title == "One More Time"
    assert res.tracks[0].artist == "Daft Punk"
    assert res.tracks[0].duration_seconds == 210
    assert res.tracks[1].artist == "Justice"

    csv_text = "Title,Artist,Album\nAround The World,Daft Punk,Homework\nSafe and Sound,Justice,Woman\n"
    res_csv = importer.extract_text_or_m3u(csv_text, default_name="Electro")
    assert len(res_csv.tracks) == 2
    assert res_csv.tracks[0].title == "Around The World"
    assert res_csv.tracks[0].artist == "Daft Punk"
    assert res_csv.tracks[0].album == "Homework"


@pytest.mark.asyncio
@respx.mock
async def test_deezer_extraction_mocked() -> None:
    mock_payload = {
        "title": "Top Hits",
        "description": "Chart toppers",
        "picture_xl": "https://cdn.deezer.com/art.jpg",
        "nb_tracks": 2,
        "tracks": {
            "data": [
                {
                    "id": 1001,
                    "title": "Blinding Lights",
                    "duration": 200,
                    "isrc": "USUM71900001",
                    "artist": {"name": "The Weeknd"},
                    "album": {"title": "After Hours", "cover_xl": "https://cdn.deezer.com/alb.jpg"},
                },
                {
                    "id": 1002,
                    "title": "Save Your Tears",
                    "duration": 215,
                    "isrc": "USUM71900002",
                    "artist": {"name": "The Weeknd"},
                    "album": {"title": "After Hours", "cover_xl": "https://cdn.deezer.com/alb.jpg"},
                },
            ]
        },
    }
    respx.get("https://api.deezer.com/playlist/12345").respond(200, json=mock_payload)

    async with httpx.AsyncClient() as client:
        importer = PlaylistImporter(client)
        res = await importer.extract_deezer("playlist", "12345")
        assert res.title == "Top Hits"
        assert len(res.tracks) == 2
        assert res.tracks[0].title == "Blinding Lights"
        assert res.tracks[0].isrc == "USUM71900001"
        assert res.tracks[0].deezer_id == "1001"


@pytest.mark.asyncio
@respx.mock
async def test_spotify_embed_extraction_mocked() -> None:
    next_data = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "name": "Today's Top Hits",
                            "subtitle": "Popular Songs",
                            "visualIdentity": {"image": [{"url": "https://i.scdn.co/art.jpg"}]},
                            "trackList": [
                                {
                                    "title": "As It Was",
                                    "subtitle": "Harry Styles",
                                    "duration": 167000,
                                    "uri": "spotify:track:123",
                                }
                            ],
                        }
                    }
                }
            }
        }
    }
    html = f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></body></html>'
    respx.get("https://open.spotify.com/embed/playlist/top_hits").respond(200, text=html)

    async with httpx.AsyncClient() as client:
        importer = PlaylistImporter(client)
        res = await importer.extract_spotify("playlist", "top_hits")
        assert res.title == "Today's Top Hits"
        assert len(res.tracks) == 1
        assert res.tracks[0].title == "As It Was"
        assert res.tracks[0].artist == "Harry Styles"
        assert res.tracks[0].duration_seconds == 167


@respx.mock
def test_playlist_inspect_and_confirm_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Mock local Navidrome search: returns local match for 'Around The World'
    async def _fake_nav_query(self: Any, path: str, params: Any = None) -> dict[str, Any]:
        if "search3" in path:
            return {
                "subsonic-response": {
                    "status": "ok",
                    "searchResult3": {
                        "song": [
                            {
                                "id": "local_track_99",
                                "title": "Around The World",
                                "artist": "Daft Punk",
                                "album": "Homework",
                                "duration": 429,
                            }
                        ]
                    },
                }
            }
        return {"subsonic-response": {"status": "ok"}}

    monkeypatch.setattr(NavidromeProxy, "query_json", _fake_nav_query)

    # 2. Mock Deezer search for missing tracks
    respx.get("https://api.deezer.com/search").respond(
        200,
        json={
            "data": [
                {
                    "id": 8888,
                    "title": "One More Time",
                    "duration": 320,
                    "artist": {"name": "Daft Punk"},
                    "album": {"id": 777, "title": "Discovery", "cover_xl": "https://cdn.deezer.com/disc.jpg"},
                    "preview": "https://cdn.deezer.com/prev.mp3",
                }
            ]
        },
    )

    app = create_app(data_dir=tmp_path / "data", enable_mdns=False, enable_dashboard_port_3000=False)
    with TestClient(app) as client:
        # A) Inspect Playlist via multi-line text input
        text_content = (
            "Daft Punk - Around The World\n"
            "Daft Punk - One More Time\n"
        )
        inspect_res = client.post("/api/cadence/playlists/inspect", json={"content": text_content})
        assert inspect_res.status_code == 200
        preview = inspect_res.json()
        assert "previewId" in preview
        assert preview["totalTracks"] == 2
        assert preview["inLibraryCount"] == 1
        assert preview["missingCount"] == 1

        t0 = preview["tracks"][0]
        assert t0["title"] == "Around The World"
        assert t0["inLibrary"] is True
        assert t0["trackId"] == "local_track_99"

        t1 = preview["tracks"][1]
        assert t1["title"] == "One More Time"
        assert t1["inLibrary"] is False
        assert t1["trackId"].startswith("ext_dz_")

        # B) Confirm Import
        confirm_res = client.post(
            "/api/cadence/playlists/confirm",
            json={
                "previewId": preview["previewId"],
                "name": "My Custom Discovery",
                "autoDownload": True,
            },
        )
        assert confirm_res.status_code == 200
        conf_data = confirm_res.json()
        assert conf_data["success"] is True
        assert conf_data["name"] == "My Custom Discovery"
        assert conf_data["trackCount"] == 2
        assert conf_data["autoDownloadEnqueued"] == 1  # 1 missing track enqueued to watchdog

        pid = conf_data["playlistId"]
        rt = app.state.runtime
        assert pid in rt.metadata.playlists
        assert rt.metadata.playlists[pid]["name"] == "My Custom Discovery"
        assert rt.metadata.user_playlist_tracks[pid] == ["local_track_99", t1["trackId"]]

        # C) List imported playlists
        list_res = client.get("/api/cadence/playlists")
        assert list_res.status_code == 200
        playlists = list_res.json()["playlists"]
        assert any(p["id"] == pid for p in playlists)

        # D) Web UI serves the Cadence Console SPA, whose bundle wires the
        #    Playlist Importer endpoints (inspect-url / confirm-import).
        dash_res = client.get("/dashboard")
        assert dash_res.status_code == 200
        assert "Cadence Console" in dash_res.text

        import re as _re

        asset_paths = _re.findall(r'(?:src|href)="(/assets/[^"]+\.js)"', dash_res.text)
        assert asset_paths, "SPA bundle must be referenced by index.html"
        bundle_text = "\n".join(client.get(a).text for a in asset_paths)
        assert "playlists/inspect-url" in bundle_text
        assert "playlists/confirm" in bundle_text
