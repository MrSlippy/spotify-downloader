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
        self.errors = []

    async def pool_download(self, song):
        await asyncio.sleep(0)
        if song.name in self.fail:
            self.errors.append(
                f"{song.url} - LookupError: No results found for song: {song.name}"
            )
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
    monkeypatch.setattr(routes, "pending_selections", {})
    monkeypatch.setattr(routes, "failed_downloads", {})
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
    assert notices.errors == []
    assert tracker.songs[songs[1].url].message == "Error"

    # The reason is kept with the song and shown on its row, with a retry
    failures = routes.failed_downloads["abc123"]
    assert list(failures) == [songs[1].url]
    reason = failures[songs[1].url][1]
    assert reason.startswith("No matching audio was found on YouTube.")
    assert "No results found for song: two" in reason

    for song in songs:
        song.cover_url = song.album_name = song.artist = ""
    page = routes.templates.get_template("download-list.html.j2").render(
        client_song_downloads=list(tracker.songs.values()),
        status=notices.status,
        errors=[],
        failures={url: why for url, (_, why) in failures.items()},
    )
    assert "No matching audio was found on YouTube." in page
    assert "Retry failed (1)" in page
    assert page.count("/client/download/retry?song=") == 1
    assert "retry?song=https%3A//open.spotify.com/track/two" in page


def retry(song_url=""):
    """Fail song two of two, then retry with the downloader working again"""

    songs = [make_song("one"), make_song("two"), make_song("three")]

    async def run():
        client = await routes.get_or_restore_client("abc123")
        client.downloader.fail.update({"two", "three"})
        await routes.start_download(client, songs=songs)
        client.downloader.fail.clear()
        client.downloader.downloaded.clear()
        await read(
            await routes.handle_post_client_download_retry(
                {"client_id": "abc123"}, song=song_url
            )
        )
        await finish_background_tasks()
        return client

    return asyncio.run(run()), songs


def test_retry_all_downloads_every_failed_song():
    client, _ = retry()

    assert sorted(client.downloader.downloaded) == ["three", "two"]
    assert routes.failed_downloads["abc123"] == {}
    assert routes.client_notices["abc123"].status == "Finished: 2 of 2 downloaded."


def test_retry_one_song_leaves_the_other_failures():
    client, songs = retry(song_url="https://open.spotify.com/track/two")

    assert client.downloader.downloaded == ["two"]
    assert list(routes.failed_downloads["abc123"]) == [songs[2].url]


def test_retrying_an_unknown_song_downloads_nothing():
    client, _ = retry(song_url="https://open.spotify.com/track/nope")

    assert client.downloader.downloaded == []
    assert len(routes.failed_downloads["abc123"]) == 2


def test_failure_is_shown_while_the_rest_still_downloads():
    songs = [make_song("one"), make_song("two")]

    async def run():
        client = await routes.get_or_restore_client("abc123")
        client.downloader.fail.add("one")
        slow = asyncio.Event()
        real = client.downloader.pool_download

        async def pool_download(song):
            if song.name == "two":
                await slow.wait()
            return await real(song)

        client.downloader.pool_download = pool_download
        task = routes.start_download(client, songs=songs)
        for _ in range(5):
            await asyncio.sleep(0)

        seen = dict(routes.failed_downloads["abc123"])
        still_running = not task.done()
        slow.set()
        await task
        return seen, still_running

    seen, still_running = asyncio.run(run())

    assert still_running
    assert list(seen) == [songs[0].url]
    assert "No matching audio" in seen[songs[0].url][1]


def test_failure_without_a_reason_says_so():
    song = make_song("one")
    assert "gave no reason" in routes.failure_reason(None, song, (song, None))
    assert routes.failure_reason(None, song, OSError("Permission denied: /music")) == (
        "The server isn't allowed to write to the music folder. "
        "(OSError: Permission denied: /music)"
    )


def test_text_search_error_is_shown(monkeypatch):
    def broken(term, kind=""):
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
    monkeypatch.setattr(
        routes,
        "search_everything",
        lambda term, kind="": {
            "songs": [],
            "albums": [],
            "playlists": [],
            "artists": [],
        },
    )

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

    def slow(term, kind=""):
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
    def slow(term, kind=""):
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
    assert "Choose songs" in page
    assert "/select?q=https%3A//open.spotify.com/album/a1" in page
    assert "/select?q=https%3A//open.spotify.com/playlist/p1" in page
    assert "/select?q=https%3A//open.spotify.com/artist/r1" in page
    # Every kind has a download button, an artist's asks first because it
    # can be hundreds of songs
    assert page.count("@post('/client/download/')") == 1
    assert page.count("@post('/client/download/all')") == 3
    assert page.count("if (confirm(") == 1
    assert page.count('title="Download everything by this artist"') == 1
    assert page.count('title="Download the whole album"') == 1
    assert page.count('title="Download the whole playlist"') == 1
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


def make_listed_song(name, album="Album", list_name="INSIDE"):
    song = make_song(name)
    song.artists = ["Artist"]
    song.album_name = album
    song.list_name = list_name
    return song


def test_pasted_link_opens_the_choose_page_without_downloading(monkeypatch):
    def must_not_run(*args, **kwargs):
        pytest.fail("a pasted link must not download or look anything up")

    monkeypatch.setattr(routes, "get_simple_songs", must_not_run)
    monkeypatch.setattr(routes, "start_download", must_not_run)

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": ALBUM_URL}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "/select?q=https%3A%2F%2Fopen.spotify.com%2Falbum%2Fabc" in body
    assert not routes.background_tasks


def test_album_button_opens_the_choose_page_without_downloading(monkeypatch):
    monkeypatch.setattr(
        routes, "start_download", lambda *a, **k: pytest.fail("must not download")
    )

    async def run():
        response = await routes.handle_post_client_download(
            {"client_id": "abc123", "song_url": ALBUM_URL}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "/select?q=" in body


def test_choose_page_lists_every_song_ticked(monkeypatch):
    songs = [make_listed_song("one"), make_listed_song("two")]
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **_: songs)

    async def run():
        response = await routes.handle_get_client_select(
            {"client_id": "stale-id", "select_url": ALBUM_URL}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "INSIDE" in body
    assert body.count('class="checkbox song-pick"') == 2
    assert 'value="0" checked' in body and 'value="1" checked' in body
    assert "Download selected" in body
    # An id the server had forgotten is restored, not replaced
    assert routes.pending_selections["stale-id"] == songs
    assert not routes.background_tasks


def test_choose_page_groups_an_artist_by_album(monkeypatch):
    songs = [
        make_listed_song("one", album="First", list_name="Artist"),
        make_listed_song("two", album="First", list_name="Artist"),
        make_listed_song("three", album="Second", list_name="Artist"),
    ]

    groups = routes.selection_groups(songs, by_album=True)

    assert [group["title"] for group in groups] == ["First", "Second"]
    assert [song["index"] for song in groups[0]["songs"]] == [0, 1]
    assert [song["index"] for song in groups[1]["songs"]] == [2]
    assert routes.selection_groups(songs, by_album=False)[0]["title"] == ""


@pytest.mark.parametrize(
    "url, message",
    [
        ("not a link", "isn"),
    ],
)
def test_choose_page_explains_what_is_wrong(url, message):
    async def run():
        response = await routes.handle_get_client_select(
            {"client_id": "", "select_url": url}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "alert-error" in body
    assert message in body


def test_choose_page_shows_lookup_errors(monkeypatch):
    def broken(query, **_):
        raise ValueError("Invalid URL")

    monkeypatch.setattr(routes, "get_simple_songs", broken)

    async def run():
        response = await routes.handle_get_client_select(
            {"client_id": "abc123", "select_url": ALBUM_URL}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "alert-error" in body
    assert "Invalid URL" in body


def choose(selected, songs):
    """List songs for a client, then download the chosen positions"""

    async def run():
        client = await routes.get_or_restore_client("abc123")
        routes.pending_selections["abc123"] = songs
        response = await routes.handle_post_client_download_selected(
            {"client_id": "abc123", "selected": selected}
        )
        body = await read(response)
        await finish_background_tasks()
        return body, client

    return asyncio.run(run())


def test_only_the_ticked_songs_are_downloaded():
    songs = [make_listed_song(name) for name in ("one", "two", "three")]

    body, client = choose("2,0", songs)

    assert "/downloads" in body
    assert sorted(client.downloader.downloaded) == ["one", "three"]
    assert routes.client_notices["abc123"].status == "Finished: 2 of 2 downloaded."


@pytest.mark.parametrize("selected", ["", None, "nonsense", "7,-1,1.5"])
def test_nothing_ticked_downloads_nothing(selected):
    songs = [make_listed_song("one"), make_listed_song("two")]

    body, client = choose(selected, songs)

    assert "Tick at least one song" in body
    assert "/downloads" not in body
    assert client.downloader.downloaded == []


def test_expired_list_asks_for_a_reload():
    async def run():
        response = await routes.handle_post_client_download_selected(
            {"client_id": "abc123", "selected": "0"}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "expired" in body
    assert not routes.background_tasks


def test_choose_page_waits_for_a_new_browsers_session():
    """A browser's first request has no client id yet, retry instead of failing"""

    async def run():
        response = await routes.handle_get_client_select(
            {"client_id": "", "select_url": ALBUM_URL}
        )
        return await read(response)

    body = asyncio.run(run())

    assert "Starting your session" in body
    assert "alert-error" not in body
    assert "spotdl_session_retry" in body
    assert "location.reload" in body


def test_choose_page_scripts_are_in_the_page_not_the_patch():
    """A script inside patched-in markup never runs, so the buttons would be dead"""

    page = (
        routes.templates.env.loader.get_source(routes.templates.env, "select.html.j2")
    )[0]
    patch = routes.templates.get_template("select-list.html.j2").render(
        title="INSIDE",
        total=1,
        groups=routes.selection_groups([make_listed_song("one")], by_album=False),
    )

    assert "<script" not in patch
    for function in ("pickSongs", "pickedSongs", "countPickedSongs"):
        assert f"function {function}(" in page
        assert f"{function}(" in patch


def test_album_download_button_downloads_every_song(monkeypatch):
    songs = [make_listed_song("one"), make_listed_song("two")]
    queries = []

    def fake_get_simple_songs(query, **_):
        queries.append(query)
        return songs

    monkeypatch.setattr(routes, "get_simple_songs", fake_get_simple_songs)

    async def run():
        response = await routes.handle_post_client_download_all(
            {"client_id": "abc123", "song_url": ALBUM_URL}
        )
        body = await read(response)
        client = app_state.clients["abc123"]
        await finish_background_tasks()
        return body, client

    body, client = asyncio.run(run())

    assert "/downloads" in body
    assert queries == [[ALBUM_URL]]
    assert sorted(client.downloader.downloaded) == ["one", "two"]
    assert routes.client_notices["abc123"].status == "Finished: 2 of 2 downloaded."


def test_download_all_ignores_anything_but_a_spotify_link(monkeypatch):
    monkeypatch.setattr(
        routes, "start_download", lambda *a, **k: pytest.fail("must not download")
    )

    async def run():
        response = await routes.handle_post_client_download_all(
            {"client_id": "abc123", "song_url": "https://example.com/album/abc"}
        )
        return await read(response)

    assert "/downloads" not in asyncio.run(run())


def test_search_can_be_limited_to_one_kind():
    albums = [
        wrap(
            "Album",
            {"name": f"Album {index}", "uri": f"spotify:album:a{index}"},
        )
        for index in range(30)
    ]
    response = dict(SEARCH_RESPONSE, albumsV2={"items": albums})

    everything = routes.parse_grouped_search(response)
    only_albums = routes.parse_grouped_search(response, only="albums")

    assert len(everything["albums"]) == routes.SEARCH_GROUP_LIMITS["albums"]
    assert len(only_albums["albums"]) == routes.SEARCH_RESULT_LIMIT
    assert only_albums["songs"] == []
    assert only_albums["playlists"] == []
    assert only_albums["artists"] == []


@pytest.mark.parametrize(
    "value, expected",
    [("albums", "albums"), ("songs", "songs"), ("", ""), (None, ""), ("junk", "")],
)
def test_unknown_search_kinds_mean_everything(value, expected):
    assert routes.search_kind(value) == expected


def test_search_handler_passes_the_chosen_kind(monkeypatch):
    seen = []

    def fake_search(term, kind=""):
        seen.append((term, kind))
        return {"songs": [], "albums": [], "playlists": [], "artists": []}

    monkeypatch.setattr(routes, "search_everything", fake_search)

    async def run():
        response = await routes.handle_get_client_search(
            {"client_id": "abc123", "search_term": "fire", "search_kind": "albums"}
        )
        return await read(response)

    body = asyncio.run(run())

    assert seen == [("fire", "albums")]
    assert "No albums found" in body
