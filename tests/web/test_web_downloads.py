import asyncio
import logging
import time
from types import SimpleNamespace

import pytest

from spotdl.types.options import DownloaderOptions
from spotdl.utils import web as web_utils
from spotdl.utils.config import DOWNLOADER_OPTIONS
from spotdl.utils.web import app_state
from spotdl.web import routes

ALBUM_URL = "https://open.spotify.com/album/abc"


def make_song(name):
    return SimpleNamespace(
        name=name,
        display_name=f"Artist - {name}",
        url=f"https://open.spotify.com/track/{name}",
    )


class FakeTracker:
    def __init__(self):
        self.songs = {}

    def update(self, song, progress, message):
        self.songs[song.url] = SimpleNamespace(
            song=song, progress=progress, message=message, path=None
        )


class FakeDownloader:
    """A downloader that never touches the network or ffmpeg"""

    def __init__(self, settings):
        self.settings = dict(settings)
        self.progress_handler = SimpleNamespace(progress_tracker=FakeTracker())
        self.downloaded = []
        self.fail = set()

    async def pool_download(self, song):
        await asyncio.sleep(0)
        if song.name in self.fail:
            return song, None
        self.downloaded.append(song.name)
        return song, f"/music/{song.name}.mp3"


@pytest.fixture(autouse=True)
def fake_app_state(monkeypatch):
    monkeypatch.setattr(
        app_state,
        "downloader_settings",
        DownloaderOptions(**DOWNLOADER_OPTIONS),  # type: ignore
        raising=False,
    )
    monkeypatch.setattr(app_state, "loop", None, raising=False)
    monkeypatch.setattr(
        app_state, "logger", logging.getLogger("spotdl-test"), raising=False
    )
    monkeypatch.setattr(app_state, "clients", {})
    monkeypatch.setattr(
        app_state, "web_settings", {"web_use_output_dir": True}, raising=False
    )
    monkeypatch.setattr(routes, "client_notices", {})
    monkeypatch.setattr(routes, "busy_clients", {})
    monkeypatch.setattr(routes, "background_tasks", set())
    monkeypatch.setattr(
        web_utils, "Downloader", lambda settings, loop=None: FakeDownloader(settings)
    )


async def read(response):
    """Collect the events a handler sends as text"""

    return "".join(
        [
            chunk if isinstance(chunk, str) else chunk.decode()
            async for chunk in response.body_iterator
        ]
    )


async def finish_background_tasks():
    while routes.background_tasks:
        await asyncio.gather(*routes.background_tasks)


def test_album_url_downloads_every_song(monkeypatch):
    songs = [make_song("one"), make_song("two"), make_song("three")]
    queries = []

    def fake_get_simple_songs(query, **_):
        queries.append(query)
        return songs

    monkeypatch.setattr(routes, "get_simple_songs", fake_get_simple_songs)

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": ALBUM_URL}
        )
        body = await read(response)
        client = app_state.clients["abc123"]
        await finish_background_tasks()
        return body, client

    body, client = asyncio.run(run())

    assert "/downloads" in body
    assert queries == [[ALBUM_URL]]
    assert sorted(client.downloader.downloaded) == ["one", "three", "two"]
    assert routes.client_notices["abc123"].status == "Finished: 3 of 3 downloaded."
    assert routes.client_notices["abc123"].errors == []
    assert not routes.busy_clients


def test_unknown_client_id_is_restored_under_the_same_id(monkeypatch):
    """After a server restart the browser still sends its old id"""

    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **_: [])

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "stale-id", "search_term": ALBUM_URL}
        )
        body = await read(response)
        await finish_background_tasks()
        return body

    body = asyncio.run(run())

    assert "/downloads" in body
    assert "stale-id" in app_state.clients


def test_url_without_usable_session_shows_a_message():
    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "", "search_term": ALBUM_URL}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "alert-error" in body
    assert "/downloads" not in body
    assert not app_state.clients


def test_failed_lookup_is_shown_on_the_downloads_page(monkeypatch):
    def broken(query, **_):
        raise ValueError("Invalid URL")

    monkeypatch.setattr(routes, "get_simple_songs", broken)

    async def run():
        client = await routes.get_or_restore_client("abc123")
        return await routes.start_download(client, ALBUM_URL)

    assert asyncio.run(run()) is False

    notices = routes.client_notices["abc123"]
    assert notices.status is None
    assert len(notices.errors) == 1
    assert "Invalid URL" in notices.errors[0]

    page = routes.templates.get_template("download-list.html.j2").render(
        client_song_downloads=[], status=notices.status, errors=notices.errors
    )
    assert "Invalid URL" in page
    assert "No downloads are queued" not in page


def test_failed_songs_are_counted_and_reported(monkeypatch):
    songs = [make_song("one"), make_song("two")]
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **_: songs)

    async def run():
        client = await routes.get_or_restore_client("abc123")
        client.downloader.fail.add("two")
        succeeded = await routes.start_download(client, ALBUM_URL)
        return succeeded, client

    succeeded, client = asyncio.run(run())
    notices = routes.client_notices["abc123"]
    tracker = client.downloader.progress_handler.progress_tracker

    assert succeeded is False
    assert notices.status == "Finished: 1 of 2 downloaded."
    assert len(notices.errors) == 1
    assert "Artist - two" in notices.errors[0]
    assert tracker.songs[songs[1].url].message == "Error"


def test_text_search_error_is_shown(monkeypatch):
    def broken(term):
        raise RuntimeError("spotify is down")

    monkeypatch.setattr(routes, "search_everything", broken)

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": "some song"}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "alert-error" in body
    assert "spotify is down" in body


def test_text_search_with_no_results_says_so(monkeypatch):
    monkeypatch.setattr(routes, "search_everything", lambda term: {"songs": [], "albums": [], "playlists": [], "artists": []})

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": "<b>nothing</b>"}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "No results" in body
    assert "<b>nothing</b>" not in body


def test_slow_search_does_not_block_the_server(monkeypatch):
    """The event loop must keep running while Spotify is being queried"""

    def slow(term):
        time.sleep(0.3)
        return {"songs": [], "albums": [], "playlists": [], "artists": []}

    monkeypatch.setattr(routes, "search_everything", slow)

    async def run():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        task = asyncio.ensure_future(ticker())
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": "some song"}
        )
        await read(response)
        task.cancel()
        return ticks

    assert asyncio.run(run()) >= 5


def test_search_timeout_is_reported(monkeypatch):
    def slow(term):
        time.sleep(0.3)
        return {"songs": [], "albums": [], "playlists": [], "artists": []}

    monkeypatch.setattr(routes, "search_everything", slow)
    monkeypatch.setattr(routes, "SEARCH_TIMEOUT", 0.05)

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": "some song"}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "alert-error" in body
    assert "answer within" in body


def test_search_builds_results_from_one_spotify_call(monkeypatch):
    """Results must not need a metadata lookup per song, that takes minutes"""

    items = [
        {
            "id": f"id{index}",
            "name": f"Song {index}",
            "explicit": index == 0,
            "artists": [{"name": "Artist A"}, {"name": "Artist B"}],
            "album": {"name": "Album", "images": [{"url": "http://cover/big"}]},
        }
        for index in range(100)
    ]
    items.insert(1, None)
    calls = []

    def fake_search(term):
        calls.append(term)
        return {"tracks": {"items": items}}

    monkeypatch.setattr(routes.Song, "search", staticmethod(fake_search))
    monkeypatch.setattr(
        routes.Song,
        "from_url",
        classmethod(lambda cls, url: pytest.fail("looked up a single song")),
    )

    songs = routes.search_songs("some song")

    assert calls == ["some song"]
    assert len(songs) == routes.SEARCH_RESULT_LIMIT
    assert songs[0].name == "Song 0"
    assert songs[0].explicit is True
    assert songs[0].artists == ["Artist A", "Artist B"]
    assert songs[0].album_name == "Album"
    assert songs[0].cover_url == "http://cover/big"
    assert songs[0].url == "https://open.spotify.com/track/id0"



def wrap(typename, data):
    return {"data": dict(data, __typename=typename)}


SEARCH_RESPONSE = {
    "tracksV2": {
        "items": [
            {
                "item": {
                    "data": {
                        "__typename": "Track",
                        "name": "A <b>Song</b>",
                        "uri": "spotify:track:t1",
                        "contentRating": {"label": "EXPLICIT"},
                        "artists": {
                            "items": [
                                {"profile": {"name": "Artist A"}},
                                {"profile": {"name": "Artist B"}},
                            ]
                        },
                        "albumOfTrack": {
                            "name": "An Album",
                            "coverArt": {"sources": [{"url": "http://cover/t1"}]},
                        },
                    }
                }
            },
            {"item": {"data": {"__typename": "NotFound"}}},
            None,
        ]
    },
    "albumsV2": {
        "items": [
            wrap(
                "Album",
                {
                    "name": "An Album",
                    "uri": "spotify:album:a1",
                    "type": "ALBUM",
                    "date": {"year": 2021},
                    "artists": {"items": [{"profile": {"name": "Artist A"}}]},
                    "coverArt": {"sources": [{"url": "http://cover/a1"}]},
                },
            ),
            wrap("PreRelease", {"name": "Not out yet"}),
        ]
    },
    "playlists": {
        "items": [
            wrap(
                "Playlist",
                {
                    "name": "A Playlist",
                    "uri": "spotify:playlist:p1",
                    "ownerV2": {"data": {"name": "Someone"}},
                    "images": {"items": [{"sources": [{"url": "http://cover/p1"}]}]},
                },
            ),
            wrap("Playlist", {"name": "No link", "uri": None}),
        ]
    },
    "artists": {
        "items": [
            wrap(
                "Artist",
                {
                    "profile": {"name": "Artist A"},
                    "uri": "spotify:artist:r1",
                    "visuals": {"avatarImage": None},
                },
            )
        ]
    },
}


def test_search_results_are_sorted_by_kind():
    results = routes.parse_grouped_search(SEARCH_RESPONSE)

    assert [card["url"] for card in results["songs"]] == [
        "https://open.spotify.com/track/t1"
    ]
    assert results["songs"][0]["explicit"] is True
    assert results["songs"][0]["subtitle"] == "Artist A \u2022 Artist B"
    assert results["songs"][0]["detail"] == "An Album"
    assert [card["url"] for card in results["albums"]] == [
        "https://open.spotify.com/album/a1"
    ]
    assert results["albums"][0]["detail"] == "Album \u2022 2021"
    assert [card["url"] for card in results["playlists"]] == [
        "https://open.spotify.com/playlist/p1"
    ]
    assert results["playlists"][0]["subtitle"] == "By Someone"
    assert [card["url"] for card in results["artists"]] == [
        "https://open.spotify.com/artist/r1"
    ]
    assert results["artists"][0]["cover_url"] is None


def test_search_page_labels_each_kind():
    results = routes.parse_grouped_search(SEARCH_RESPONSE)

    page = routes.templates.get_template("search-list.html.j2").render(
        results=results, groups=routes.SEARCH_GROUPS
    )

    for heading in ("Songs", "Albums", "Playlists", "Artists"):
        assert heading in page
    assert "Download the whole album" in page
    assert "Download the whole playlist" in page
    assert "Download everything by this artist" in page
    assert "https://open.spotify.com/album/a1" in page
    assert "A &lt;b&gt;Song&lt;/b&gt;" in page
    assert "<b>Song</b>" not in page


def test_empty_kinds_are_left_out_of_the_page():
    results = {"songs": [], "albums": [], "playlists": [], "artists": []}
    results["albums"] = routes.parse_grouped_search(SEARCH_RESPONSE)["albums"]

    page = routes.templates.get_template("search-list.html.j2").render(
        results=results, groups=routes.SEARCH_GROUPS
    )

    assert "Albums" in page
    assert "Songs" not in page
    assert "Playlists" not in page


def test_search_falls_back_to_songs_only(monkeypatch):
    """If the combined search breaks, songs must still be found"""

    def broken(term):
        raise RuntimeError("spotify changed something")

    song = SimpleNamespace(
        name="Song",
        url="https://open.spotify.com/track/t1",
        artists=["Artist A"],
        album_name="Album",
        cover_url=None,
        explicit=False,
    )
    monkeypatch.setattr(routes, "grouped_search", broken)
    monkeypatch.setattr(routes, "search_songs", lambda term: [song])
    monkeypatch.setattr(
        routes.SpotifyClient, "is_using_official_api", classmethod(lambda cls: False)
    )

    results = routes.search_everything("some song")

    assert [card["name"] for card in results["songs"]] == ["Song"]
    assert results["albums"] == []


def test_album_button_starts_download_and_shows_the_queue(monkeypatch):
    songs = [make_song("one"), make_song("two")]
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **_: songs)

    async def run():
        response = await routes.handle_post_client_download(
            {"client_id": "abc123", "song_url": ALBUM_URL}
        )
        body = await read(response)
        client = app_state.clients["abc123"]
        await finish_background_tasks()
        return body, client

    body, client = asyncio.run(run())

    assert "/downloads" in body
    assert sorted(client.downloader.downloaded) == ["one", "two"]


def test_status_names_the_list_being_downloaded(monkeypatch):
    songs = [make_song("one"), make_song("two")]
    for song in songs:
        song.list_name = "INSIDE"
    seen = []

    class Recorder(routes.ClientNotices):
        def __setattr__(self, name, value):
            if name == "status":
                seen.append(value)
            super().__setattr__(name, value)

    monkeypatch.setattr(routes, "ClientNotices", Recorder)
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **_: songs)

    async def run():
        client = await routes.get_or_restore_client("abc123")
        return await routes.start_download(client, ALBUM_URL)

    assert asyncio.run(run()) is True
    assert "Downloading 2 songs from INSIDE..." in seen
