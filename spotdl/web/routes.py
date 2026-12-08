"""
Module which contains the web client routes and functions.
"""

# pylint: disable=too-many-lines

import asyncio
import html
import re
import uuid
from pathlib import Path
from urllib.parse import quote
from typing import Any, Dict, List, Optional, Set, Tuple, cast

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
from spotdl.utils.spotify import SpotifyClient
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

# How many search results to show, songs and then the other kinds.
SEARCH_RESULT_LIMIT = 20
SEARCH_GROUP_LIMITS = {"albums": 8, "playlists": 8, "artists": 5}

# The kinds of search result, in the order they are shown.
SEARCH_GROUPS = [
    ("songs", "Songs", "Song", "Download this song"),
    ("albums", "Albums", "Album", "Download the whole album"),
    ("playlists", "Playlists", "Playlist", "Download the whole playlist"),
    ("artists", "Artists", "Artist", "Download everything by this artist"),
]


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

# Songs that failed to download, per client id and then per song url, with the
# reason. Kept so the downloads page can show why and offer a retry.
failed_downloads: Dict[str, Dict[str, Tuple[Song, str]]] = {}

# What a downloader error means in plain words, matched on lower case text
AGE_HINT = "YouTube says this is age restricted, it needs a cookies file."
FAILURE_HINTS = [
    ("no results found", "No matching audio was found on YouTube."),
    ("confirm your age", AGE_HINT),
    ("age-restricted", AGE_HINT),
    ("inappropriate for some users", AGE_HINT),
    ("not a bot", "YouTube is treating this server as a bot, try again later."),
    ("429", "YouTube is rate limiting this server, try again later."),
    ("too many requests", "YouTube is rate limiting this server, try again later."),
    ("video unavailable", "The matching YouTube video is unavailable."),
    ("permission denied", "The server isn't allowed to write to the music folder."),
    ("no space left", "The music folder's disk is full."),
    ("timed out", "The connection timed out, try again."),
    ("timeout", "The connection timed out, try again."),
    ("ffmpeg", "Converting the audio failed."),
]
MAX_REASON_LENGTH = 300

# Reloads the page shortly, by when the browser has stored its client id.
# Gives up after a few tries so a broken session can't reload forever.
SESSION_RETRY_SCRIPT = """
(() => {
    const key = 'spotdl_session_retry';
    const tries = Number(sessionStorage.getItem(key) || 0);
    if (tries < 3) {
        sessionStorage.setItem(key, String(tries + 1));
        setTimeout(() => window.location.reload(), 800);
        return;
    }
    sessionStorage.removeItem(key);
    const message = document.querySelector('#select-list .alert span');
    if (message) {
        message.textContent =
            "Your session isn't ready. Reload the page and try again.";
    }
})();
"""

# The songs behind the link each client is choosing from, in the order they
# are listed on the page. The page sends back positions in this list.
pending_selections: Dict[str, List[Song]] = {}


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
async def search(q: Optional[str], request: Request, kind: Optional[str] = None):
    """
    Handle the search input.
    """
    return templates.TemplateResponse(
        request=request,
        name="search.html.j2",
        context={
            "__version__": __version__,
            "search_term": q,
            "search_kind": search_kind(kind),
        },
    )


@router.get("/select")
async def select(q: Optional[str], request: Request):
    """
    Handle the page for choosing which songs of a link to download.
    """
    return templates.TemplateResponse(
        request=request,
        name="select.html.j2",
        context={"__version__": __version__, "select_url": q or ""},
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
    kind = search_kind((datastar_signals or {}).get("search_kind"))
    is_valid_url = validate_search_term(signals.search_term)

    if is_valid_url:
        # Show what the link contains and let the user choose, don't download
        app_state.logger.info(
            f"[{signals.client_id}] Valid URL detected, showing its songs..."
        )
        yield SSE.redirect(select_page_url(signals.search_term))
        return

    try:
        # The Spotify lookup blocks, keep it off the event loop
        results = await asyncio.wait_for(
            asyncio.to_thread(search_everything, signals.search_term, kind),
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

    if not any(results.values()):
        what = kind if kind else "results"
        yield SSE.patch_elements(
            search_message(
                f'No {what} found for "{signals.search_term}".', kind="alert-info"
            )
        )
        return

    yield SSE.patch_elements(
        templates.get_template("search-list.html.j2").render(
            results=results,
            groups=SEARCH_GROUPS,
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
                failures={
                    url: reason
                    for url, (_, reason) in failed_downloads.get(
                        client.client_id, {}
                    ).items()
                },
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


@router.get("/client/select")
@datastar_response
async def handle_get_client_select(datastar_signals: ReadSignals):
    """
    List the songs behind a link so the user can choose which to download.
    """
    signals = handle_signals(datastar_signals)
    url = str((datastar_signals or {}).get("select_url") or "")
    app_state.logger.info(f"[{signals.client_id}] Listing songs of: {url}")

    if not validate_search_term(url):
        yield SSE.patch_elements(
            select_message("That isn't a Spotify song, album, playlist or artist link.")
        )
        return

    client = await get_or_restore_client(signals.client_id)
    if client is None:
        # A browser's first ever request has no client id yet, it arrives
        # with the response to /client/load. Reload once that has happened.
        yield SSE.patch_elements(
            select_message("Starting your session...", kind="alert-info")
        )
        yield SSE.execute_script(SESSION_RETRY_SCRIPT)
        return

    try:
        songs = await fetch_songs(client, url)
    except asyncio.TimeoutError:
        app_state.logger.error(f"[{signals.client_id}] Timed out reading {url}")
        yield SSE.patch_elements(
            select_message(
                f"Spotify didn't answer within {LIST_TIMEOUT} seconds. "
                "It may be rate limiting this server, try again later."
            )
        )
        return
    except Exception as exception:  # pylint: disable=broad-exception-caught
        app_state.logger.error(
            f"[{signals.client_id}] Couldn't read {url}: {exception}"
        )
        yield SSE.patch_elements(select_message(f"Couldn't read the link: {exception}"))
        return

    if not songs:
        yield SSE.patch_elements(
            select_message("Spotify returned no songs for this link.")
        )
        return

    pending_selections[client.client_id] = songs
    yield SSE.execute_script("sessionStorage.removeItem('spotdl_session_retry');")
    yield SSE.patch_elements(
        templates.get_template("select-list.html.j2").render(
            title=selection_title(songs),
            total=len(songs),
            groups=selection_groups(songs, by_album="/artist/" in url),
        )
    )


@router.post("/client/download/all")
@datastar_response
async def handle_post_client_download_all(datastar_signals: ReadSignals):
    """
    Download everything behind an album or playlist link, without choosing.
    Used by the download button of an album or playlist search result.
    """
    signals = handle_signals(datastar_signals)
    if not validate_search_term(signals.song_url):
        app_state.logger.warning(
            f"[{signals.client_id}] Not a Spotify link: {signals.song_url}"
        )
        return

    client = await get_or_restore_client(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot load downloads."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return

    start_download(client, signals.song_url)
    yield SSE.redirect("/downloads")


@router.post("/client/download/retry")
@datastar_response
async def handle_post_client_download_retry(
    datastar_signals: ReadSignals, song: str = ""
):
    """
    Try failed downloads again, one song if its url is given, else all of them.
    """
    signals = handle_signals(datastar_signals)
    client = await get_or_restore_client(signals.client_id)
    if client is None:
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return

    failures = failed_downloads.get(client.client_id, {})
    urls = [song] if song else list(failures)
    songs = [failures.pop(url)[0] for url in urls if url in failures]
    if not songs:
        return

    app_state.logger.info(f"[{client.client_id}] Retrying {len(songs)} song(s)")
    tracker = client.downloader.progress_handler.progress_tracker
    for retried in songs:
        tracker.update(retried, 0, "Queued")

    start_download(client, songs=songs)


@router.post("/client/download/selected")
@datastar_response
async def handle_post_client_download_selected(datastar_signals: ReadSignals):
    """
    Download the songs the user ticked on the choose page.
    """
    signals = handle_signals(datastar_signals)
    client = await get_or_restore_client(signals.client_id)
    songs = pending_selections.get(signals.client_id)
    if client is None or not songs:
        yield SSE.patch_elements(
            select_status("This list has expired. Reload the page and choose again.")
        )
        return

    chosen = chosen_songs(songs, (datastar_signals or {}).get("selected"))
    if not chosen:
        yield SSE.patch_elements(select_status("Tick at least one song first."))
        return

    app_state.logger.info(
        f"[{signals.client_id}] Chose {len(chosen)} of {len(songs)} song(s)"
    )
    start_download(client, songs=chosen)
    yield SSE.redirect("/downloads")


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


def search_kind(value: Any) -> str:
    """
    Get the kind of result a search is limited to: "songs", "albums",
    "playlists", "artists", or "" for all of them.
    """

    kinds = {key for key, _, _, _ in SEARCH_GROUPS}

    return value if isinstance(value, str) and value in kinds else ""


def spotify_url(uri: Optional[str]) -> Optional[str]:
    """
    Turn a `spotify:album:id` uri into an open.spotify.com url.
    """

    parts = (uri or "").split(":")
    if len(parts) != 3 or parts[0] != "spotify" or not parts[2]:
        return None

    return f"https://open.spotify.com/{parts[1]}/{parts[2]}"


def first_image(sources: Any) -> Optional[str]:
    """
    Get the url of the first image in a list of image sources.
    """

    if isinstance(sources, list) and sources and isinstance(sources[0], dict):
        return sources[0].get("url")

    return None


def artist_names(artists: Any) -> List[str]:
    """
    Get the artist names from a search result's artists.
    """

    names = []
    for artist in (artists or {}).get("items") or []:
        name = ((artist or {}).get("profile") or {}).get("name")
        if name:
            names.append(name)

    return names


def result_card(  # pylint: disable=too-many-arguments
    name: Any,
    url: Optional[str],
    *,
    subtitle: str = "",
    detail: str = "",
    cover_url: Optional[str] = None,
    explicit: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Build one entry of the search result list, or None if it can't be used.
    """

    if not name or not url:
        return None

    return {
        "name": str(name),
        "url": url,
        "subtitle": subtitle,
        "detail": detail,
        "cover_url": cover_url,
        "explicit": explicit,
    }


def parse_grouped_search(
    search_data: Dict[str, Any], only: str = ""
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Sort Spotify's combined search response into songs, albums, playlists
    and artists.

    ### Arguments
    - search_data: The `searchV2` part of the response.
    - only: Keep just this kind, and show more of it.

    ### Returns
    - a dict with a list of result cards for each kind.
    """

    results: Dict[str, List[Dict[str, Any]]] = {
        "songs": [],
        "albums": [],
        "playlists": [],
        "artists": [],
    }

    def add(group: str, card: Optional[Dict[str, Any]], limit: int) -> None:
        if only:
            limit = SEARCH_RESULT_LIMIT if group == only else 0
        if card is not None and len(results[group]) < limit:
            results[group].append(card)

    for item in (search_data.get("tracksV2") or {}).get("items") or []:
        data = ((item or {}).get("item") or {}).get("data") or {}
        if data.get("__typename") != "Track":
            continue
        album = data.get("albumOfTrack") or {}
        add(
            "songs",
            result_card(
                data.get("name"),
                spotify_url(data.get("uri")),
                subtitle=" \u2022 ".join(artist_names(data.get("artists"))),
                detail=album.get("name") or "",
                cover_url=first_image((album.get("coverArt") or {}).get("sources")),
                explicit=(data.get("contentRating") or {}).get("label") == "EXPLICIT",
            ),
            SEARCH_RESULT_LIMIT,
        )

    for item in (search_data.get("albumsV2") or {}).get("items") or []:
        data = (item or {}).get("data") or {}
        if data.get("__typename") != "Album":
            continue
        year = (data.get("date") or {}).get("year")
        kind = str(data.get("type") or "album").replace("_", " ").capitalize()
        add(
            "albums",
            result_card(
                data.get("name"),
                spotify_url(data.get("uri")),
                subtitle=" \u2022 ".join(artist_names(data.get("artists"))),
                detail=f"{kind} \u2022 {year}" if year else kind,
                cover_url=first_image((data.get("coverArt") or {}).get("sources")),
            ),
            SEARCH_GROUP_LIMITS["albums"],
        )

    for item in (search_data.get("playlists") or {}).get("items") or []:
        data = (item or {}).get("data") or {}
        if data.get("__typename") != "Playlist":
            continue
        owner = ((data.get("ownerV2") or {}).get("data") or {}).get("name")
        images = (data.get("images") or {}).get("items") or []
        add(
            "playlists",
            result_card(
                data.get("name"),
                spotify_url(data.get("uri")),
                subtitle=f"By {owner}" if owner else "",
                cover_url=(
                    first_image((images[0] or {}).get("sources")) if images else None
                ),
            ),
            SEARCH_GROUP_LIMITS["playlists"],
        )

    for item in (search_data.get("artists") or {}).get("items") or []:
        data = (item or {}).get("data") or {}
        if data.get("__typename") != "Artist":
            continue
        avatar = (data.get("visuals") or {}).get("avatarImage") or {}
        add(
            "artists",
            result_card(
                (data.get("profile") or {}).get("name"),
                spotify_url(data.get("uri")),
                detail="All albums and singles",
                cover_url=first_image(avatar.get("sources")),
            ),
            SEARCH_GROUP_LIMITS["artists"],
        )

    return results


def grouped_search(search_term: str, only: str = "") -> Dict[str, List[Dict[str, Any]]]:
    """
    Search Spotify for songs, albums, playlists and artists in one request.
    Only works with the default (free) Spotify client, whose search already
    fetches all of them and then drops everything but the songs.
    """

    # pylint: disable=import-outside-toplevel
    from spotapi.public import client_pool
    from spotapi.song import Song as SpotapiSong

    client = client_pool.get()
    try:
        response = SpotapiSong(client=client).query_songs(
            search_term, limit=SEARCH_RESULT_LIMIT
        )
    finally:
        client_pool.put(client)

    return parse_grouped_search(response["data"]["searchV2"], only)


def search_everything(
    search_term: str, only: str = ""
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Search Spotify and sort the results by kind, so the user can tell a song
    from an album, playlist or artist. Falls back to songs only when the
    combined search isn't available.

    ### Arguments
    - search_term: The search term to use.
    - only: Limit the results to "songs", "albums", "playlists" or "artists".

    ### Returns
    - a dict with a list of result cards for each kind.
    """

    if not SpotifyClient.is_using_official_api():
        try:
            return grouped_search(search_term, only)
        except Exception as exception:  # pylint: disable=broad-exception-caught
            app_state.logger.warning(
                f"Combined search failed, showing songs only: {exception}"
            )

    songs = []
    for song in search_songs(search_term) if only in ("", "songs") else []:
        card = result_card(
            song.name,
            song.url,
            subtitle=" \u2022 ".join(song.artists or []),
            detail=song.album_name or "",
            cover_url=song.cover_url,
            explicit=bool(song.explicit),
        )
        if card is not None:
            songs.append(card)

    return {"songs": songs, "albums": [], "playlists": [], "artists": []}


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


def select_page_url(url: str) -> str:
    """
    Get the address of the choose page for a Spotify url.
    """

    return f"/select?q={quote(url, safe='')}"


def select_message(message: str, kind: str = "alert-error") -> str:
    """
    Render a message in place of the list of songs to choose from.
    """

    return f"""
        <span id="select-list" class="hero-content">
            <div class="alert {kind} shadow-lg">
                <span>{html.escape(message)}</span>
            </div>
        </span>
    """


def select_status(message: str) -> str:
    """
    Render a message next to the download button of the choose page.
    """

    return f"""
        <div id="select-status">
            <div class="alert alert-error shadow-lg my-2">
                <span>{html.escape(message)}</span>
            </div>
        </div>
    """


def selection_title(songs: List[Song]) -> str:
    """
    Name the list of songs on the choose page.
    """

    list_names = {getattr(song, "list_name", None) for song in songs}
    if len(list_names) == 1 and None not in list_names and "" not in list_names:
        return str(list_names.pop())
    if len(songs) == 1:
        return songs[0].display_name

    return "Choose songs"


def selection_groups(songs: List[Song], by_album: bool) -> List[Dict[str, Any]]:
    """
    Arrange songs for the choose page. Each song keeps its position in the
    full list, that is what the page sends back.

    ### Arguments
    - songs: The songs, in order.
    - by_album: Put each album in a group of its own, used for artists.

    ### Returns
    - a list of groups, each with a title and its songs.
    """

    groups: List[Dict[str, Any]] = []
    for index, song in enumerate(songs):
        title = (getattr(song, "album_name", None) or "") if by_album else ""
        if not groups or groups[-1]["title"] != title:
            groups.append({"title": title, "songs": []})
        groups[-1]["songs"].append(
            {
                "index": index,
                "name": song.name or song.url,
                "artists": ", ".join(song.artists or []),
                "album": "" if by_album else (song.album_name or ""),
            }
        )

    return groups


def chosen_songs(songs: List[Song], selected: Any) -> List[Song]:
    """
    Get the songs at the positions the page sent back.

    ### Arguments
    - songs: The songs that were listed.
    - selected: Comma separated positions, as sent by the page.

    ### Returns
    - the chosen songs in list order, ignoring anything that isn't a position.
    """

    positions = set()
    for part in str(selected or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) < len(songs):
            positions.add(int(part))

    return [songs[position] for position in sorted(positions)]


async def fetch_songs(client: Client, url: str) -> List[Song]:
    """
    Get the songs behind a song, album, playlist or artist url. The Spotify
    lookup blocks, so it runs off the event loop.

    ### Errors
    - asyncio.TimeoutError: if Spotify takes longer than LIST_TIMEOUT.
    """

    settings = client.downloader.settings

    return await asyncio.wait_for(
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


def start_download(
    client: Client, url: str = "", songs: Optional[List[Song]] = None
) -> "asyncio.Task[Any]":
    """
    Download songs in the background, either the ones given or everything
    behind a song, album, playlist or artist url.

    ### Arguments
    - client: The client that asked for the download.
    - url: The Spotify url, used when no songs are given.
    - songs: The songs to download.

    ### Returns
    - the background task, it finishes when all songs are done.
    """

    busy_clients[client.client_id] = client
    task = asyncio.ensure_future(run_download(client, url, songs))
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


async def download_one(client: Client, song: Song) -> bool:
    """
    Download one song. A failure is noted with its reason straight away, so
    the downloads page can show it while the rest of a list is still going.

    ### Arguments
    - client: The client that asked for the download.
    - song: The song to download.

    ### Returns
    - True if the song was downloaded.
    """

    failures = failed_downloads.setdefault(client.client_id, {})
    result: Any
    try:
        result = await client.downloader.pool_download(song)
    except Exception as exception:  # pylint: disable=broad-exception-caught
        result = exception

    if not isinstance(result, BaseException) and result[1] is not None:
        failures.pop(song.url, None)
        return True

    reason = failure_reason(client.downloader, song, result)
    app_state.logger.error(f"Failure downloading {song.name}: {reason}")
    client.downloader.progress_handler.progress_tracker.update(song, 0, "Error")
    failures[song.url] = (song, reason)
    return False


async def run_download(
    client: Client, url: str = "", songs: Optional[List[Song]] = None
) -> bool:
    """
    Download the given songs, or fetch the songs behind a url and download
    them all. Problems are logged and put on the client's downloads page,
    this never raises.

    ### Arguments
    - client: The client that asked for the download.
    - url: The Spotify url, used when no songs are given.
    - songs: The songs to download.

    ### Returns
    - True if every song was downloaded.
    """

    notices = get_notices(client.client_id)
    what = url or f"{len(songs or [])} chosen song(s)"
    app_state.logger.info(f"[{client.client_id}] Download requested: {what}")

    # Use the server's output setting, clients can't choose where files go
    if app_state.web_settings.get("web_use_output_dir", False):
        client.downloader.settings["output"] = app_state.downloader_settings["output"]
    else:
        client.downloader.settings["output"] = str(
            (get_spotdl_path() / f"web/sessions/{client.client_id}").absolute()
        )

    try:
        if songs is None:
            notices.status = "Reading from Spotify..."
            songs = await fetch_songs(client, url)
        if not songs:
            raise ValueError("Spotify returned no songs for this link.")

        app_state.logger.info(f"[{client.client_id}] Downloading {len(songs)} song(s)")
        total = len(songs)
        list_names = {getattr(song, "list_name", None) for song in songs}
        source = ""
        if len(list_names) == 1 and None not in list_names and "" not in list_names:
            source = f" from {list_names.pop()}"
        notices.status = (
            f"Downloading {total} song{'s' if total != 1 else ''}{source}..."
        )

        # Show the whole queue straight away, not just the songs in progress
        tracker = client.downloader.progress_handler.progress_tracker
        for song in songs:
            if song.url not in tracker.songs:
                tracker.update(song, 0, "Queued")

        results = await asyncio.gather(*(download_one(client, song) for song in songs))
        failed = results.count(False)

        notices.status = f"Finished: {total - failed} of {total} downloaded."
        return failed == 0

    except asyncio.TimeoutError:
        app_state.logger.error(f"Error downloading! Timed out reading {what}")
        notices.status = None
        notices.add_error(
            f"Spotify didn't answer within {LIST_TIMEOUT} seconds for {what}. "
            "It may be rate limiting this server, try again later."
        )
    except Exception as exception:  # pylint: disable=broad-exception-caught
        app_state.logger.error(f"Error downloading! {exception}")
        notices.status = None
        notices.add_error(f"Couldn't download {what}: {exception}")

    return False


def explain_failure(raw: str) -> str:
    """
    Turn a downloader error into something a person can act on.

    ### Arguments
    - raw: The error text, may be empty.

    ### Returns
    - a plain explanation, followed by the original text if there is one.
    """

    raw = " ".join(raw.split())
    if len(raw) > MAX_REASON_LENGTH:
        raw = raw[:MAX_REASON_LENGTH] + "..."
    if not raw:
        return "The downloader gave no reason, the server log may say more."

    lowered = raw.lower()
    for needle, hint in FAILURE_HINTS:
        if needle in lowered:
            return f"{hint} ({raw})"

    return raw


def failure_reason(downloader: Any, song: Song, result: Any) -> str:
    """
    Find out why a song wasn't downloaded.

    ### Arguments
    - downloader: The downloader that tried, it keeps a list of its errors.
    - song: The song that failed.
    - result: What the download returned or raised.

    ### Returns
    - the reason, in plain words where it is a known one.
    """

    if isinstance(result, BaseException):
        return explain_failure(f"{result.__class__.__name__}: {result}")

    # The downloader swallows its errors and notes them as "<url> - <error>"
    prefix = f"{song.url} - "
    for error in reversed(getattr(downloader, "errors", None) or []):
        if str(error).startswith(prefix):
            return explain_failure(str(error)[len(prefix) :])

    return explain_failure("")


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

    if "/track/" not in signals.song_url:
        # A whole album, playlist or artist, let the user choose its songs
        yield SSE.redirect(select_page_url(signals.song_url))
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
