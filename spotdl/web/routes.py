"""
Module which contains the web client routes and functions.
"""

import asyncio
import html
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, cast

# from datastar_py.sse import DatastarEvent
from datastar_py.fastapi import ReadSignals
from datastar_py.fastapi import (
    ServerSentEventGenerator as SSE,  # DatastarResponse,; read_signals,
)
from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

from spotdl._version import __version__
from spotdl.download.downloader import AUDIO_PROVIDERS, LYRICS_PROVIDERS
from spotdl.utils.config import get_spotdl_path
from spotdl.utils.ffmpeg import FFMPEG_FORMATS
from spotdl.types.song import Song
from spotdl.utils.search import get_simple_songs
from spotdl.utils.web import Client, app_state, validate_search_term
from spotdl.web.utils import Signals, datastar_response, handle_signals

__all__ = ["router"]

router = APIRouter()

templates = Jinja2Templates(directory=Path(__file__).parent / "components")

# Client ids are used in session directory names, so keep them path-safe.
CLIENT_ID_REGEX = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Seconds to wait for Spotify before telling the user instead of hanging.
SEARCH_TIMEOUT = 90
LIST_TIMEOUT = 600

# How many error messages to keep per client for the downloads page.
MAX_NOTICE_ERRORS = 20

# How many search results to show.
SEARCH_RESULT_LIMIT = 20


class ClientNotices:
    """
    Status line and error messages shown on a client's downloads page.
    """

    def __init__(self) -> None:
        self.status: Optional[str] = None
        self.errors: List[str] = []

    def add_error(self, message: str) -> None:
        """
        Remember an error message, keeping only the most recent ones.
        """

        self.errors.append(message)
        del self.errors[:-MAX_NOTICE_ERRORS]


# Notices per client id. Kept here, not on the Client, so they survive a
# client being re-created after its page was closed.
client_notices: Dict[str, ClientNotices] = {}

# Downloads run as background tasks so that they survive the page navigating
# away. Keep references so the tasks aren't garbage collected, and keep the
# clients that own them so a returning page gets the same client back.
background_tasks: Set["asyncio.Task[Any]"] = set()
busy_clients: Dict[str, Client] = {}


# PATHS


@router.get("/")
async def home(request: Request):
    """
    Handle the home page request.
    """
    return templates.TemplateResponse(
        request=request,
        name="home.html.j2",
        context={"__version__": __version__},
    )


@router.get("/search")
async def search(q: Optional[str], request: Request):
    """
    Handle the search input.
    """
    return templates.TemplateResponse(
        request=request,
        name="search.html.j2",
        context={"__version__": __version__, "search_term": q},
    )


@router.get("/downloads")
async def downloads(request: Request):
    """
    Handle the downloads page request.
    """
    return templates.TemplateResponse(
        request=request,
        name="downloads.html.j2",
        context={
            "__version__": __version__,
        },
    )


# ACTIONS


@router.get("/client/load")
@datastar_response
async def handle_get_client_load(datastar_signals: ReadSignals):
    """
    Handle the loading of the client.
    """
    app_state.logger.info("Loading client...")
    signals = handle_signals(datastar_signals)
    if not signals.client_id:
        # Generate a new client ID if not provided
        app_state.logger.warning("No client ID provided, generating a new one.")
        signals.client_id = uuid.uuid4().hex
        client = Client(signals.client_id)
    else:
        found_client = await get_or_restore_client(signals.client_id)
        if found_client is None:
            # The id isn't usable, give the browser a new one
            app_state.logger.warning(
                f"Client {signals.client_id} not usable, creating new client..."
            )
            signals.client_id = uuid.uuid4().hex
            client = Client(signals.client_id)
        else:
            client = found_client
    await client.connect()

    # First send the client ID and then the home template.
    yield SSE.patch_elements("""<div id="status"></div>""")
    # Send the client ID to the client
    yield SSE.patch_signals(
        {
            "client_id": client.client_id,
        }
    )
    try:
        while True:
            yield SSE.patch_elements(f"""<div id="overall-completed-tasks">
                {len(client.downloader.progress_handler.progress_tracker.songs)}
                </div>""")
            await asyncio.sleep(1)
    finally:
        app_state.logger.info(f"[{signals.client_id}] Unloading client...")
        await client.disconnect()


@router.get("/client/search")
@datastar_response
async def handle_get_client_search(datastar_signals: ReadSignals):
    """
    Handle the search input.
    """
    app_state.logger.info("Loading search...")
    signals = handle_signals(datastar_signals)
    app_state.logger.info(f"[{signals.client_id}] Search term: {signals.search_term}")
    is_valid_url = validate_search_term(signals.search_term)

    if is_valid_url:
        client = await get_or_restore_client(signals.client_id)
        if client is None:
            yield SSE.patch_elements(
                search_message(
                    "Your session isn't ready yet. Reload the page and try again.",
                )
            )
            return

        # Start the download in the background, then show the downloads page.
        # The download must not depend on this response, the redirect ends it.
        app_state.logger.info(
            f"[{signals.client_id}] Valid URL detected, redirecting to downloads..."
        )
        signals.song_url = signals.search_term
        start_download(client, signals.song_url)
        yield SSE.redirect("/downloads")
        return

    try:
        # The Spotify lookup blocks, keep it off the event loop
        songs = await asyncio.wait_for(
            asyncio.to_thread(search_songs, signals.search_term),
            timeout=SEARCH_TIMEOUT,
        )
    except asyncio.TimeoutError:
        app_state.logger.error(
            f"[{signals.client_id}] Search timed out: {signals.search_term}"
        )
        yield SSE.patch_elements(
            search_message(
                f"Spotify didn't answer within {SEARCH_TIMEOUT} seconds. "
                "It may be rate limiting this server, try again later.",
            )
        )
        return
    except Exception as exception:  # pylint: disable=broad-exception-caught
        app_state.logger.error(f"[{signals.client_id}] Search failed! {exception}")
        yield SSE.patch_elements(search_message(f"Search failed: {exception}"))
        return

    if not songs:
        yield SSE.patch_elements(
            search_message(
                f"No results for \"{signals.search_term}\".", kind="alert-info"
            )
        )
        return

    yield SSE.patch_elements(
        templates.get_template("search-list.html.j2").render(
            songs=songs,
        )
    )


@router.get("/client/downloads")
@datastar_response
async def handle_get_client_downloads(datastar_signals: ReadSignals):
    """
    Handle the retrieval of client downloads.
    """
    app_state.logger.info("Loading downloads...")
    signals = handle_signals(datastar_signals)
    app_state.logger.info(f"[{signals.client_id}] Downloads requested.")
    client = await get_or_restore_client(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"[{signals.client_id}] Client not found, cannot load downloads."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return
    notices = get_notices(client.client_id)
    while True:
        client_song_downloads = (
            client.downloader.progress_handler.progress_tracker.songs
        )
        yield SSE.patch_elements(
            templates.get_template("download-list.html.j2").render(
                client_song_downloads=list(client_song_downloads.values()),
                status=notices.status,
                errors=list(notices.errors),
            )
        )
        await asyncio.sleep(1)


@router.get("/client/settings")
@datastar_response
async def handle_get_client_settings(datastar_signals: ReadSignals):
    """
    Handle the retrieval of client settings.
    """
    signals = handle_signals(datastar_signals)
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot update settings."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return
    app_state.logger.info(f"[{signals.client_id}] Sending client settings...")
    yield SSE.patch_signals(
        {
            "downloader_settings": cast(Any, client.downloader_settings),
        }
    )


@router.post("/client/settings")
@datastar_response
async def handle_post_client_settings(datastar_signals: ReadSignals):
    """
    Handle the update of client settings.
    """
    signals = handle_signals(datastar_signals)
    client = Client.get_instance(signals.client_id)
    error = None
    if client is not None and signals.downloader_settings is not None:
        app_state.logger.info(f"[{signals.client_id}] Updating settings...")
        try:
            client.update_settings(signals.downloader_settings)
        except ValueError as exception:
            error = str(exception)
            app_state.logger.warning(
                f"[{signals.client_id}] Invalid settings, not saved: {error}"
            )

    if client is not None and error is None:
        yield SSE.patch_elements("""
                <div id="settings-status">
                    <div id="settings-is-saved" class="alert alert-success shadow-lg">
                        <div>
                            <svg 
                            xmlns="http://www.w3.org/2000/svg" 
                            class="stroke-current flex-shrink-0 h-6 w-6" 
                            fill="none"
                            viewBox="0 0 24 24">
                                <path 
                                stroke-linecap="round" 
                                stroke-linejoin="round" 
                                stroke-width="2"
                                d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
                            </svg>
                            <span>Changes saved</span>
                        </div>
                    </div>
                </div>
            """)
        yield SSE.patch_signals(
            {
                "downloader_settings": cast(Any, client.downloader_settings),
            }
        )
    else:
        if client is None:
            app_state.logger.warning(
                f"[{signals.client_id}] Client not found, cannot update settings."
            )
            yield SSE.patch_elements(
                templates.get_template("status-disconnected.html.j2").render()
            )
        else:
            # Put the settings shown in the UI back to the saved ones
            yield SSE.patch_signals(
                {
                    "downloader_settings": cast(Any, client.downloader_settings),
                }
            )
        yield SSE.patch_elements("""
                <div id="settings-status">
                    <div id="settings-is-not-saved" class="alert alert-error shadow-lg">
                        <div>
                            <svg 
                            xmlns="http://www.w3.org/2000/svg" 
                            class="stroke-current 
                            flex-shrink-0 h-6 w-6" 
                            fill="none"
                            viewBox="0 0 24 24">
                                <path 
                                stroke-linecap="round" 
                                stroke-linejoin="round" 
                                stroke-width="2"
                d="M10 14l2-2m0 0l2-2m-2 2l-2-2m2 2l2 2m7-2a9 9 0 11-18 0 9 9 0 0118 0z" 
                            />
                            </svg>
                            <span>Error! Unable to save settings</span>
                        </div>
                    </div>
                </div>
            """)
    #  sleep for 3 seconds then clear the status message
    await asyncio.sleep(3)
    yield SSE.patch_elements("""
            <div id="settings-status">
            </div>
        """)


@router.post("/client/download/")
@datastar_response
async def handle_post_client_download(datastar_signals: ReadSignals):
    """
    Handle the download request from the client.
    """
    signals = handle_signals(datastar_signals)
    async for update in gen_download(signals):
        yield update


# HELPERS


def get_notices(client_id: str) -> ClientNotices:
    """
    Get the notices shown on a client's downloads page.
    """

    return client_notices.setdefault(client_id, ClientNotices())


def search_songs(search_term: str) -> List[Song]:
    """
    Search Spotify and build the result list from that single response.

    `get_search_results` fetches the full metadata of every result, which is
    several requests for each of up to 100 songs, one after another. That
    takes minutes, and the result list only shows the name, artists, album
    and cover. The full metadata is fetched when a song is downloaded.

    ### Arguments
    - search_term: The search term to use.

    ### Returns
    - the first SEARCH_RESULT_LIMIT results as Song objects.
    """

    raw_search_results = Song.search(search_term)
    items = (raw_search_results.get("tracks") or {}).get("items") or []

    songs: List[Song] = []
    for item in items:
        if not item or not item.get("id"):
            continue
        album = item.get("album") or {}
        images = album.get("images") or []
        artists = [artist["name"] for artist in item.get("artists") or []]
        songs.append(
            Song.from_missing_data(
                name=item.get("name"),
                artists=artists,
                artist=artists[0] if artists else None,
                album_name=album.get("name"),
                song_id=item["id"],
                explicit=bool(item.get("explicit")),
                url=f"https://open.spotify.com/track/{item['id']}",
                cover_url=images[0]["url"] if images else None,
            )
        )
        if len(songs) >= SEARCH_RESULT_LIMIT:
            break

    return songs


def search_message(message: str, kind: str = "alert-error") -> str:
    """
    Render a message in place of the search results.
    """

    return f"""
        <span id="search-list" class="hero-content">
            <div class="alert {kind} shadow-lg">
                <span>{html.escape(message)}</span>
            </div>
        </span>
    """


async def get_or_restore_client(client_id: str) -> Optional[Client]:
    """
    Get the client for an id, re-creating it under the same id if the server
    no longer knows it (after a restart, or once the page was closed for a
    while). Browsers keep their id, so handing out a different one would leave
    requests that are already on their way pointing at a client that is gone.

    ### Arguments
    - client_id: The id the browser sent.

    ### Returns
    - the client, or None if the id is empty or not path-safe.
    """

    client = app_state.clients.get(client_id)
    if client is not None:
        return client

    if not client_id or not CLIENT_ID_REGEX.match(client_id):
        return None

    client = busy_clients.get(client_id)
    if client is None:
        app_state.logger.warning(f"Client {client_id} not found, restoring it...")
        client = Client(client_id)
    await client.connect()

    return client


def start_download(client: Client, url: str) -> "asyncio.Task[Any]":
    """
    Download a song, album, playlist or artist url in the background.

    ### Arguments
    - client: The client that asked for the download.
    - url: The Spotify url.

    ### Returns
    - the background task, it finishes when all songs are done.
    """

    busy_clients[client.client_id] = client
    task = asyncio.ensure_future(run_download(client, url))
    background_tasks.add(task)

    def finished(done: "asyncio.Task[Any]") -> None:
        background_tasks.discard(done)
        still_busy = any(
            getattr(other, "client_id", None) == client.client_id
            for other in background_tasks
        )
        if not still_busy:
            busy_clients.pop(client.client_id, None)

    task.client_id = client.client_id  # type: ignore[attr-defined]
    task.add_done_callback(finished)

    return task


async def run_download(client: Client, url: str) -> bool:
    """
    Fetch the songs behind a url and download them all. Problems are logged
    and put on the client's downloads page, this never raises.

    ### Arguments
    - client: The client that asked for the download.
    - url: The Spotify url.

    ### Returns
    - True if every song was downloaded.
    """

    notices = get_notices(client.client_id)
    app_state.logger.info(f"[{client.client_id}] Download requested: {url}")

    # Use the server's output setting, clients can't choose where files go
    if app_state.web_settings.get("web_use_output_dir", False):
        client.downloader.settings["output"] = app_state.downloader_settings["output"]
    else:
        client.downloader.settings["output"] = str(
            (get_spotdl_path() / f"web/sessions/{client.client_id}").absolute()
        )

    try:
        notices.status = "Reading from Spotify..."
        settings = client.downloader.settings
        # Handles songs as well as albums, playlists and artists. It blocks,
        # so keep it off the event loop.
        songs = await asyncio.wait_for(
            asyncio.to_thread(
                get_simple_songs,
                [url],
                use_ytm_data=settings["ytm_data"],
                playlist_numbering=settings["playlist_numbering"],
                albums_to_ignore=settings["ignore_albums"],
                album_type=settings["album_type"],
                playlist_retain_track_cover=settings["playlist_retain_track_cover"],
            ),
            timeout=LIST_TIMEOUT,
        )
        if not songs:
            raise ValueError("Spotify returned no songs for this link.")

        app_state.logger.info(f"[{client.client_id}] Downloading {len(songs)} song(s)")
        total = len(songs)
        notices.status = f"Downloading {total} song{'s' if total != 1 else ''}..."

        # Show the whole queue straight away, not just the songs in progress
        tracker = client.downloader.progress_handler.progress_tracker
        for song in songs:
            if song.url not in tracker.songs:
                tracker.update(song, 0, "Queued")

        results = await asyncio.gather(
            *(client.downloader.pool_download(song) for song in songs),
            return_exceptions=True,
        )

        failed = 0
        for song, result in zip(songs, results):
            if isinstance(result, BaseException):
                failed += 1
                app_state.logger.error(f"Failure downloading {song.name}: {result}")
                tracker.update(song, 0, "Error")
                notices.add_error(f"{song.display_name}: {result}")
            elif result[1] is None:
                failed += 1
                app_state.logger.error(f"Failure downloading {song.name}")
                tracker.update(song, 0, "Error")
                notices.add_error(
                    f"{song.display_name}: download failed, "
                    "see the server log for the reason."
                )

        notices.status = f"Finished: {total - failed} of {total} downloaded."
        return failed == 0

    except asyncio.TimeoutError:
        app_state.logger.error(f"Error downloading! Timed out reading {url}")
        notices.status = None
        notices.add_error(
            f"Spotify didn't answer within {LIST_TIMEOUT} seconds for {url}. "
            "It may be rate limiting this server, try again later."
        )
    except Exception as exception:  # pylint: disable=broad-exception-caught
        app_state.logger.error(f"Error downloading! {exception}")
        notices.status = None
        notices.add_error(f"Couldn't download {url}: {exception}")

    return False


async def gen_download(signals: Signals):
    """
    Download a song for the client and update its button in the search list.
    """
    client = await get_or_restore_client(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot load downloads."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return

    button_id = html.escape(f"download-{signals.song_url}", quote=True)
    yield SSE.patch_elements(f"""
            <button id="{button_id}" class="btn btn-primary btn-square loading">
                </button>
        """)

    # Shielded so the download carries on if the page is closed meanwhile
    succeeded = await asyncio.shield(start_download(client, signals.song_url))

    icon = "clarity:check-line" if succeeded else "clarity:error-standard-line"
    style = "btn-primary" if succeeded else "btn-error"
    title = "Downloaded" if succeeded else "Failed, see the downloads page"
    yield SSE.patch_elements(f"""
        <button id="{button_id}" class="btn {style} btn-square" title="{title}">
                <iconify-icon icon="{icon}" style="font-size: 24px"></iconify-icon>
            </button>
    """)


# COMPONENTS


@router.get("/client/component/settings-content")
@datastar_response
async def handle_get_client_component_settings(datastar_signals: ReadSignals):
    """
    Handle the request for the client settings component.
    """
    signals = handle_signals(datastar_signals)
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot update settings."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return
    app_state.logger.info(f"[{signals.client_id}] Loading settings view...")
    # clear state
    yield SSE.patch_elements("""<div id="component-settings-content"></div>""")
    # render the settings content
    yield SSE.patch_elements(
        templates.get_template("settings-content.html.j2").render(
            downloader_settings=client.downloader_settings,
            AUDIO_PROVIDERS=AUDIO_PROVIDERS,
            LYRICS_PROVIDERS=LYRICS_PROVIDERS,
            FORMATS=FFMPEG_FORMATS.keys(),
        )
    )
    # spotify_client = SpotifyClient()
    # print(f"{spotify_client = }")
    yield SSE.patch_signals(
        {
            "downloader_settings": cast(Any, client.downloader_settings),
            # "spotify_settings": {
            #     "client_id": spotify_client.credential_manager.client_id
            # },
        }
    )


@router.get("/client/component/search-input-rotating-placeholder")
@datastar_response
async def handle_client_component_search_input_rotating_placeholder():
    """
    Handle the search input rotating placeholder component.
    """
    app_state.logger.info("Loading rotating-placeholder...")
    placeholder_items = [
        "All Eyes On Me - Bo Burnham",
        "https://open.spotify.com/track/4vfN00PlILRXy5dcXHQE9M?si=e4d9e7c044dd4a8f",
        "Lil Wayne",
        "Drive - Miley Cyrus",
        "Sofia - TMG",
        "Lightning Crashes - Live",
    ]
    index = 0
    while True:
        t = templates.get_template("search-input-rotating-placeholder.html.j2").render(
            placeholder_item=placeholder_items[index]
        )
        yield SSE.patch_elements(t)
        await asyncio.sleep(5)
        index += 1
        if index >= len(placeholder_items):
            index = 0
