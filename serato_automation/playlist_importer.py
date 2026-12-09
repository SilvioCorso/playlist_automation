# Serato Playlist Automation
# Playlist importer module - imports tracks from YouTube/Spotify/Amazon Music URLs
# v1.9.4:
#   - Amazon Music: support for user-playlists, playlists, albums, tracks URLs
#     (Amazon Music is a JS SPA, so we use Playwright to render the page and
#     read track attributes from the virtualized <music-image-row> elements)
# v1.9.3:
#   - YouTube: HTML page is now primary (RSS returns only ~15 newest items)
#   - YouTube: parse lockupViewModel (current UI) + playlistVideoRenderer (legacy)
#   - YouTube: robust ytInitialData extraction via bracket matching
# v1.9.2:
#   - SSL fix: uses unverified SSL context for urllib (Windows cert issue)
#   - Spotify: fixed trackList parsing — uses 'title'/'subtitle' fields
#     (Spotify embed uses these instead of 'name'/'artists'/'trackName')
#   - YouTube: improved artist/title extraction and cleaning
#   - Strips "- Topic" from channel names
#   - Removes [Official Music Video], (Original Mix), etc. from titles
#   - Smart artist detection: prefers title's first part if it looks like artist
#   - Detects record labels vs actual artists

import re
import json
import logging
import ssl
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlparse
from typing import List, Optional, Tuple

logger = logging.getLogger('serato.importer')

# Bundled CA certificates — fixes the Windows cert issue that previously forced
# SSL verification off. Falls back to the OS trust store if certifi is absent.
try:
    import certifi
    _CA_BUNDLE = certifi.where()
except ImportError:  # pragma: no cover - certifi is in requirements.txt
    _CA_BUNDLE = None


def _ssl_context() -> ssl.SSLContext:
    """Return a verified SSL context using certifi's CA bundle when available.

    Falls back to an UNVERIFIED context if certifi is not installed (some
    Windows setups don't have the right CA chain for YouTube / Spotify in the
    OS trust store — this was the original reason SSL verification was disabled).
    """
    if _CA_BUNDLE:
        return ssl.create_default_context(cafile=_CA_BUNDLE)
    # certifi not installed — fall back to unverified (Windows cert issue).
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _ssl_context_unverified() -> ssl.SSLContext:
    """Emergency fallback: unverified SSL context (the original behavior that
    worked before SSL verification was re-enabled). Used when the verified
    context fails (cert chain issue on some Windows setups)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# Strict hostname whitelist — prevents substring-spoofing (e.g. a URL like
# https://attacker.com/?x=youtube.com must NOT be treated as YouTube).
_YOUTUBE_HOSTS = {
    'youtube.com', 'www.youtube.com', 'youtu.be', 'music.youtube.com', 'm.youtube.com',
}
_SPOTIFY_HOSTS = {'open.spotify.com', 'spotify.com', 'www.spotify.com'}
_AMAZON_SUFFIXES = (
    '.amazon.com', '.amazon.it', '.amazon.de', '.amazon.fr', '.amazon.es', '.amazon.co.uk',
)


def import_playlist_from_url(url: str, config: Optional[dict] = None) -> Tuple[str, List[str]]:
    """Import playlist tracks from a YouTube, Spotify, or Amazon Music URL.

    Routing is based on the parsed hostname (strict match), never on a bare
    substring test, so spoofed URLs cannot reach the fetchers.

    The optional ``config`` dict is forwarded to the Spotify importer so it
    can use the user's Client Credentials (when configured) to bypass the
    anonymous-embed-token rate limit (which truncates Spotify playlists to
    100 tracks).
    """
    url = url.strip()
    if len(url) > 2048:
        raise ValueError("URL troppo lungo (limite 2048 caratteri).")

    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError("Schema URL non supportato. Usa http:// o https://")

    host = parsed.netloc.lower()
    # Strip optional 'user@' or port for matching.
    if '@' in host:
        host = host.split('@', 1)[1]
    if ':' in host:
        host = host.split(':', 1)[0]

    if host in _YOUTUBE_HOSTS:
        return ('YouTube', _import_youtube(url))
    if host in _SPOTIFY_HOSTS:
        return ('Spotify', _import_spotify(url, config=config))
    if host.endswith(_AMAZON_SUFFIXES) and (host.startswith('music.') or '/music/' in parsed.path):
        return ('Amazon Music', _import_amazon_music(url))

    raise ValueError(
        "URL non supportata.\n\n"
        "Formati supportati:\n"
        "- YouTube: https://www.youtube.com/playlist?list=...\n"
        "- Spotify: https://open.spotify.com/playlist/...\n"
        "- Amazon Music: https://music.amazon.it/user-playlists/... "
        "oppure /playlists/... o /albums/..."
    )


def _fetch_url(url: str, timeout: int = 30) -> str:
    """Fetch URL content using urllib.

    Tries SSL verification first (certifi); if the SSL handshake fails (cert
    chain issue on some Windows setups), falls back to an unverified context
    — the original behavior that worked before SSL verification was
    re-enabled. This prevents the import from hanging on Windows.
    """
    req = urllib.request.Request(url, headers={
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/120.0.0.0 Safari/537.36'),
        'Accept-Language': 'en-US,en;q=0.9,it;q=0.8',
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as response:
            return response.read().decode('utf-8', errors='replace')
    except ssl.SSLError:
        # SSL verification failed (cert chain issue) — retry unverified.
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context_unverified()) as response:
            return response.read().decode('utf-8', errors='replace')


# ------------------------------------------------------------------
# Text cleaning utilities
# ------------------------------------------------------------------

_JUNK_PATTERNS = [
    re.compile(r'\s*\[Official (?:Music |Lyric )?Video\]', re.IGNORECASE),
    re.compile(r'\s*\[Official Video\]', re.IGNORECASE),
    re.compile(r'\s*\[HD\]', re.IGNORECASE),
    re.compile(r'\s*\[4K\]', re.IGNORECASE),
    re.compile(r'\s*\[(?:Audio|Clip|Video)\]', re.IGNORECASE),
    re.compile(r'\s*\((?:Official (?:Music )?Video|MV|Audio|Clip)\)', re.IGNORECASE),
    re.compile(r'\s*\((?:Official|Audio)\)', re.IGNORECASE),
]


def _clean_youtube_title(title: str) -> str:
    """Remove common YouTube junk from video titles."""
    cleaned = title
    for pattern in _JUNK_PATTERNS:
        cleaned = pattern.sub('', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    cleaned = cleaned.rstrip(' -').strip()
    return cleaned


def _clean_channel_name(channel: str) -> str:
    """Clean YouTube channel/artist name."""
    cleaned = channel.strip()
    cleaned = re.sub(r'\s*[-–—]\s*Topic\s*$', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*VEVO\s*$', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*Official\s*$', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s+(?:Records|Music|Label|Entertainment)\s*$', '', cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    return cleaned


def _extract_artist_from_title(title: str) -> Tuple[str, str]:
    """Try to split a title into artist and song."""
    if ' - ' in title:
        parts = title.split(' - ', 1)
        left = parts[0].strip()
        right = parts[1].strip()
        left_words = len(left.split())
        if left_words <= 5 and len(left) < 45 and left_words >= 1:
            return (left, right)
        if len(right) < 80:
            return (left, right)

    if ' by ' in title.lower():
        idx = title.lower().index(' by ')
        artist = title[:idx].strip()
        song = title[idx + 4:].strip()
        if artist and song:
            return (artist, song)

    return ("", title)


def _is_likely_channel_not_artist(channel: str, title: str) -> bool:
    """Check if the YouTube channel name is likely a record label."""
    label_keywords = [
        'records', 'music', 'label', 'entertainment', 'publishing',
        'media', 'studio', 'production', 'group', 'radio',
        'tv', 'channel', 'distribution', 'mgmt'
    ]
    channel_lower = channel.lower()
    for kw in label_keywords:
        if kw in channel_lower:
            return True
    return False


def _build_track_entry(raw_title: str, channel: str) -> str:
    """Build a clean 'Artist - Title' string from YouTube data."""
    cleaned_title = _clean_youtube_title(raw_title)
    if not cleaned_title:
        return raw_title

    existing_artist, song = _extract_artist_from_title(cleaned_title)
    if existing_artist:
        return cleaned_title

    clean_channel = _clean_channel_name(channel)
    if not clean_channel or not song:
        return cleaned_title

    if _is_likely_channel_not_artist(clean_channel, cleaned_title):
        return cleaned_title

    if clean_channel.lower() in cleaned_title.lower():
        return cleaned_title

    if len(clean_channel) < 2:
        return cleaned_title

    return f"{clean_channel} - {cleaned_title}"


# ------------------------------------------------------------------
# YouTube import
# ------------------------------------------------------------------

def _import_youtube(url: str) -> List[str]:
    """Extract track names from YouTube playlist."""
    match = re.search(r'[?&]list=([a-zA-Z0-9_-]+)', url)
    if not match:
        raise ValueError(
            "URL YouTube non contiene un ID playlist.\n\n"
            "Assicurati che l'URL contenga ?list=ID_PLAYLIST\n"
            "Esempio: https://www.youtube.com/playlist?list=PLxxxxxx"
        )

    playlist_id = match.group(1)
    logger.info("YouTube playlist ID: %s", playlist_id)

    # Primary: HTML page — contains the full playlist (RSS caps at ~15 items).
    html_url = f"https://www.youtube.com/playlist?list={playlist_id}"
    try:
        html = _fetch_url(html_url)
        titles = _parse_youtube_html(html, playlist_id)
        if titles:
            return titles
    except Exception as e:
        logger.warning("YouTube HTML parse failed: %s", e)

    # Fallback: RSS feed (partial list, but works when HTML layout changes).
    feed_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}"
    try:
        xml_content = _fetch_url(feed_url)
        titles = _parse_youtube_feed(xml_content)
        if titles:
            logger.warning(
                "YouTube: usato feed RSS parziale (%d brani). "
                "Se mancano titoli, aggiorna l'app.",
                len(titles),
            )
            return titles
    except Exception as e:
        logger.warning("YouTube RSS feed failed: %s", e)

    raise ValueError(
        "Impossibile importare la playlist YouTube.\n\n"
        "Verifica che la playlist sia pubblica e che l'URL sia corretto."
    )


def _parse_youtube_feed(xml_content: str) -> List[str]:
    """Parse YouTube RSS feed XML to extract video titles."""
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        raise ValueError(f"Errore nel parsing XML YouTube: {e}")

    ns = {
        'atom': 'http://www.w3.org/2005/Atom',
        'yt': 'http://www.youtube.com/xml/schemas/2015',
        'media': 'http://search.yahoo.com/mrss/',
    }

    titles = []
    for entry in root.findall('atom:entry', ns):
        title_elem = entry.find('atom:title', ns)
        if title_elem is not None and title_elem.text:
            raw_title = title_elem.text.strip()
            author = entry.find('atom:author/atom:name', ns)
            channel = author.text.strip() if author is not None and author.text else ""
            track = _build_track_entry(raw_title, channel)
            titles.append(track)
            logger.info("  YT feed: raw='%s' channel='%s' -> '%s'",
                        raw_title[:50], channel[:30], track[:60])

    if not titles:
        raise ValueError(
            "Nessun brano trovato nel feed YouTube.\n"
            "La playlist potrebbe essere vuota o privata."
        )

    logger.info("YouTube RSS: trovati %d brani", len(titles))
    return titles


def _extract_yt_initial_data(html: str) -> dict:
    """Parse var ytInitialData = {...}; from a YouTube page."""
    marker = "var ytInitialData = "
    start = html.find(marker)
    if start < 0:
        raise ValueError("ytInitialData non trovato nella pagina YouTube.")
    start += len(marker)
    depth = 0
    for i in range(start, len(html)):
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                blob = html[start:i + 1]
                return json.loads(blob)
    raise ValueError("ytInitialData JSON troncato o non valido.")


def _yt_text(node) -> str:
    """Extract plain text from YouTube's text objects (runs / simpleText / content)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        if "content" in node and isinstance(node["content"], str):
            return node["content"].strip()
        if "simpleText" in node and isinstance(node["simpleText"], str):
            return node["simpleText"].strip()
        runs = node.get("runs")
        if isinstance(runs, list):
            return "".join(
                r.get("text", "") for r in runs if isinstance(r, dict)
            ).strip()
    return ""


def _extract_lockup_artist(meta: dict) -> str:
    """Artist/channel from lockupMetadataViewModel (2024+ YouTube playlist UI)."""
    rows = (
        meta.get("metadata", {})
        .get("contentMetadataViewModel", {})
        .get("metadataRows", [])
    )
    if rows:
        parts = rows[0].get("metadataParts", [])
        if parts:
            artist = _yt_text(parts[0].get("text"))
            if artist and not re.search(
                r"visualiz|views|visualisation|subscribers|iscritti",
                artist,
                re.IGNORECASE,
            ):
                return _clean_channel_name(artist)

    image = meta.get("image", {})
    avatar = image.get("decoratedAvatarViewModel", {})
    label = avatar.get("a11yLabel", "")
    if label:
        for prefix in ("Vai al canale ", "Go to channel ", "Ir al canal ", "Zum Kanal "):
            if label.startswith(prefix):
                return _clean_channel_name(label[len(prefix):])
        if "canal" in label.lower() or "channel" in label.lower():
            return _clean_channel_name(re.sub(r"^(?:Vai al |Go to )canale\s+", "", label, flags=re.I))
    return ""


def _parse_youtube_playlist_item(item: dict) -> str:
    """Parse one playlist row from ytInitialData (new or legacy format)."""
    if "lockupViewModel" in item:
        lv = item["lockupViewModel"]
        meta = lv.get("metadata", {}).get("lockupMetadataViewModel", {})
        raw_title = _yt_text(meta.get("title"))
        if not raw_title:
            return ""
        channel = _extract_lockup_artist(meta)
        track = _build_track_entry(raw_title, channel)
        logger.info("  YT lockup: raw='%s' channel='%s' -> '%s'",
                    raw_title[:50], channel[:30], track[:60])
        return track

    if "playlistVideoRenderer" in item:
        pvr = item["playlistVideoRenderer"]
        raw_title = _yt_text(pvr.get("title"))
        channel = _yt_text(pvr.get("shortBylineText"))
        if not raw_title:
            return ""
        track = _build_track_entry(raw_title, channel)
        logger.info("  YT renderer: raw='%s' channel='%s' -> '%s'",
                    raw_title[:50], channel[:30], track[:60])
        return track

    return ""


def _youtube_expected_video_count(data: dict) -> Optional[int]:
    """Read total video count from playlist sidebar stats, if present."""
    try:
        stats = (
            data["sidebar"]["playlistSidebarRenderer"]["items"][0]
            ["playlistSidebarPrimaryInfoRenderer"]["stats"]
        )
        for stat in stats:
            text = _yt_text(stat)
            if not text:
                continue
            m = re.match(r"^(\d[\d,\.]*)", text.replace("\xa0", " "))
            if m:
                return int(m.group(1).replace(",", "").replace(".", ""))
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return None


def _yt_extract_cont_token(node: dict) -> str:
    """Extract a continuation token from a continuationItemViewModel or
    continuationItemRenderer node. Handles the nested innertubeCommand path:
      continuationItemViewModel.continuationCommand.innertubeCommand.continuationCommand.token
    """
    cmd = node.get("continuationEndpoint") or node.get("continuationCommand", {})
    if "innertubeCommand" in cmd:
        cmd = cmd["innertubeCommand"]
    cont = cmd.get("continuationCommand") or cmd.get("nextContinuationData") or {}
    return cont.get("token") or cont.get("continuation") or ""


def _youtube_continuation_token(data: dict) -> str:
    """Extract browse continuation token when playlist has more pages.

    YouTube has TWO continuation points:
    1. INSIDE itemSectionRenderer.contents (the LAST item) — this is the
       REAL video continuation (loads the next 100 playlist videos).
    2. In sectionListRenderer.contents[1+] — this is a SHELF continuation
       (loads related playlists, NOT more videos).

    The previous code looked at #2 (wrong token -> shelf response). Now we
    look at #1 first (the correct video continuation), falling back to #2.
    """
    try:
        sections = (
            data["contents"]["twoColumnBrowseResultsRenderer"]["tabs"][0]
            ["tabRenderer"]["content"]["sectionListRenderer"]["contents"]
        )
    except (KeyError, IndexError, TypeError):
        return ""

    # Priority 1: look INSIDE itemSectionRenderer.contents for a
    # continuationItemViewModel at the end (the real video continuation).
    for section in sections:
        isr = section.get("itemSectionRenderer")
        if not isr:
            continue
        for item in isr.get("contents", []):
            for key in ("continuationItemRenderer", "continuationItemViewModel"):
                if key in item:
                    tok = _yt_extract_cont_token(item[key])
                    if tok:
                        return tok

    # Priority 2 (fallback): top-level sectionListRenderer contents.
    for section in sections:
        for key in ("continuationItemRenderer", "continuationItemViewModel"):
            if key not in section:
                continue
            tok = _yt_extract_cont_token(section[key])
            if tok:
                return tok
    return ""


def _collect_youtube_playlist_items(data: dict) -> List[str]:
    """Walk ytInitialData and collect all playlist video entries."""
    titles: List[str] = []
    try:
        sections = (
            data["contents"]["twoColumnBrowseResultsRenderer"]["tabs"][0]
            ["tabRenderer"]["content"]["sectionListRenderer"]["contents"]
        )
    except (KeyError, IndexError, TypeError):
        return titles

    for section in sections:
        if "itemSectionRenderer" not in section:
            continue
        for item in section["itemSectionRenderer"].get("contents", []):
            track = _parse_youtube_playlist_item(item)
            if track:
                titles.append(track)
    return titles


def _fetch_youtube_continuation(token: str, playlist_id: str) -> dict:
    """Fetch next page of playlist items via YouTube innertube browse API."""
    api_url = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
    payload = json.dumps({
        "context": {
            "client": {
                "clientName": "WEB",
                # NOTE: clientVersion is a synthetic future date. YouTube's innertube
                # API accepts a wide range; if validation tightens and continuations
                # start returning empty, the loop below stops after 3 empty pages.
                "clientVersion": "2.20260101.00.00",
                "hl": "en",
            }
        },
        "continuation": token,
        "browseId": f"VL{playlist_id}",
    }).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Origin": "https://www.youtube.com",
            "Referer": f"https://www.youtube.com/playlist?list={playlist_id}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except ssl.SSLError:
        with urllib.request.urlopen(req, timeout=30, context=_ssl_context_unverified()) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))


def _parse_youtube_continuation_response(data: dict) -> Tuple[List[str], str]:
    """Parse innertube continuation response; return (tracks, next_token).

    Handles both the old format (playlistVideoRenderer items) and the new
    format (lockupViewModel items, since YouTube changed the playlist page
    structure in late 2025). Also extracts the next-page continuation token
    from the last continuationItemViewModel in the response.
    """
    titles: List[str] = []
    next_token = ""

    endpoints = data.get("onResponseReceivedActions") or data.get("continuationContents", {})
    if isinstance(endpoints, list):
        for action in endpoints:
            cont = action.get("appendContinuationItemsAction", {})
            for item in cont.get("continuationItems", []):
                track = _parse_youtube_playlist_item(item)
                if track:
                    titles.append(track)
                # Check for a continuation token in this item (the last item
                # in the list is typically a continuationItemViewModel with
                # the next-page token).
                for key in ("continuationItemRenderer", "continuationItemViewModel"):
                    if key in item:
                        tok = _yt_extract_cont_token(item[key])
                        if tok:
                            next_token = tok

    # Legacy continuationContents path
    if not titles and isinstance(endpoints, dict):
        playlist_cont = endpoints.get("playlistVideoListContinuation", {})
        for item in playlist_cont.get("contents", []):
            track = _parse_youtube_playlist_item(item)
            if track:
                titles.append(track)
        cont_renderer = playlist_cont.get("continuations", [{}])
        if cont_renderer:
            next_data = cont_renderer[0].get("nextContinuationData", {})
            next_token = next_data.get("continuation") or next_token

    return titles, next_token


def _import_youtube_all_pages(initial_data: dict, playlist_id: str) -> List[str]:
    """Collect playlist items from initial HTML plus continuation pages."""
    titles = _collect_youtube_playlist_items(initial_data)
    expected = _youtube_expected_video_count(initial_data)
    token = _youtube_continuation_token(initial_data)

    if expected:
        logger.info("YouTube playlist: %d brani attesi, %d dal HTML iniziale",
                    expected, len(titles))

    # Only paginate when the sidebar says there are more items than we parsed.
    empty_streak = 0
    while token and (expected is None or len(titles) < expected):
        logger.info("YouTube: richiesta continuazione (%d/%s)...",
                    len(titles), expected or "?")
        try:
            cont_data = _fetch_youtube_continuation(token, playlist_id)
        except Exception as e:
            logger.warning("YouTube continuation failed: %s", e)
            break
        more, token = _parse_youtube_continuation_response(cont_data)
        if not more:
            empty_streak += 1
            if empty_streak >= 3:
                # YouTube silently changed validation — stop instead of looping.
                logger.warning(
                    "YouTube: 3 continuation pages returned 0 items; "
                    "stopping at %d/%s tracks (clientVersion may need updating).",
                    len(titles), expected or "?")
                break
            continue
        empty_streak = 0
        titles.extend(more)

    return titles


def _parse_youtube_html(html: str, playlist_id: str = "") -> List[str]:
    """Parse YouTube playlist HTML page for all video titles."""
    data = _extract_yt_initial_data(html)
    titles = _import_youtube_all_pages(data, playlist_id)

    if not titles:
        # Last-resort legacy recursive scrape (older page layouts).
        titles = [
            _clean_youtube_title(t)
            for t in _extract_yt_titles_recursive(data)
            if t and len(t) > 2
        ]
        # Deduplicate while preserving order
        seen = set()
        deduped = []
        for t in titles:
            if t not in seen:
                seen.add(t)
                deduped.append(t)
        titles = deduped

    if not titles:
        raise ValueError("Impossibile estrarre brani dalla playlist YouTube.")

    logger.info("YouTube HTML: trovati %d brani", len(titles))
    return titles


def _extract_yt_titles_recursive(data, depth=0):
    """Recursively extract video titles from YouTube JSON."""
    if depth > 15 or not isinstance(data, (dict, list)):
        return []

    titles = []
    if isinstance(data, dict):
        if 'title' in data and isinstance(data['title'], dict):
            runs = data['title'].get('runs', [])
            for run in runs:
                text = run.get('text', '').strip()
                if text and len(text) > 2:
                    titles.append(text)
        for value in data.values():
            titles.extend(_extract_yt_titles_recursive(value, depth + 1))
    elif isinstance(data, list):
        for item in data:
            titles.extend(_extract_yt_titles_recursive(item, depth + 1))
    return titles


# ------------------------------------------------------------------
# Spotify import
# ------------------------------------------------------------------

# Cache for the Client Credentials token (valid 1 hour). Avoids re-fetching
# the token on every import within the same session.
_spotify_cc_token: Optional[str] = None
_spotify_cc_token_expires: float = 0.0


def _spotify_client_credentials_token(client_id: str, client_secret: str) -> Optional[str]:
    """Obtain a Spotify Web API token via the Client Credentials flow.

    POSTs to https://accounts.spotify.com/api/token with
    grant_type=client_credentials + Basic auth (base64(client_id:client_secret)).
    Returns an access token valid for 1 hour, or None on failure. The token is
    cached so repeated imports within the same session don't re-fetch it.

    Unlike the anonymous embed token (which Spotify rate-limits to death),
    the Client Credentials token has its own generous rate limit and is the
    STANDARD way to access public Spotify data server-side.
    """
    import time as _time
    import base64 as _base64

    global _spotify_cc_token, _spotify_cc_token_expires

    # Return cached token if still valid (with a 60s safety margin).
    if _spotify_cc_token and _time.time() < _spotify_cc_token_expires - 60:
        return _spotify_cc_token

    if not client_id or not client_secret:
        return None

    creds = f"{client_id}:{client_secret}".encode("utf-8")
    b64 = _base64.b64encode(creds).decode("ascii")
    body = b"grant_type=client_credentials"
    req = urllib.request.Request(
        "https://accounts.spotify.com/api/token",
        data=body,
        headers={
            "Authorization": f"Basic {b64}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=15)
        data = json.loads(resp.read().decode())
        token = data.get("access_token")
        expires_in = data.get("expires_in", 3600)
        if token:
            _spotify_cc_token = token
            _spotify_cc_token_expires = _time.time() + expires_in
            logger.info("Spotify Client Credentials token obtained (expires in %ds)", expires_in)
            return token
    except Exception as e:
        logger.warning("Spotify Client Credentials failed: %s", e)
    return None


# Cache for the Authorization Code token (valid 1 hour). Unlike the Client
# Credentials token, this one is USER-SCOPED: it CAN access any public
# playlist, bypassing the Development Mode 403 that blocks the CC token from
# reading other users' playlists. Obtaining it requires the user to log into
# Spotify in their browser (see _spotify_auth_code_login).
_spotify_ac_token: Optional[str] = None
_spotify_ac_token_expires: float = 0.0


# Spotify redirect URI used by the Authorization Code flow. The user MUST add
# this exact URI to their Spotify Developer dashboard (app settings → Redirect
# URIs), otherwise Spotify rejects the authorize request.
_SPOTIFY_AC_REDIRECT_URI = "http://127.0.0.1:8888/callback"
_SPOTIFY_AC_PORT = 8888
# NOTE: 'playlist-read-public' is NOT a valid Spotify scope — it was causing
# 'invalid_scope' errors. Public playlists are accessible with ANY valid token
# (no scope needed). 'playlist-read-private' covers the user's private playlists.
_SPOTIFY_AC_SCOPES = "playlist-read-private"
_SPOTIFY_AC_WAIT_TIMEOUT = 120  # seconds to wait for the user's login


def _spotify_auth_code_login(client_id: str, client_secret: str) -> Optional[str]:
    """Run the Spotify Authorization Code flow for a desktop app.

    Returns a USER-SCOPED access token (valid 1 hour) or None on failure.

    Flow:
      1. Start a local HTTP server on port 8888 listening for the OAuth
         callback (daemon thread).
      2. Open the user's default browser to Spotify's authorize URL with the
         playlist-read-private + playlist-read-public scopes.
      3. Wait up to 120s for Spotify to redirect to /callback?code=...
      4. Exchange the code for an access token (POST to the token endpoint
         with Basic auth = base64(client_id:client_secret)).
      5. Cache the token so repeated imports in the same session don't
         re-prompt the user.

    IMPORTANT: the user must add ``http://127.0.0.1:8888/callback`` as a
    Redirect URI in their Spotify Developer dashboard, otherwise step 2
    fails with "INVALID_REDIRECT_URI".

    Unlike the Client Credentials token, this token is USER-SCOPED — it CAN
    read any public playlist, bypassing the Development Mode 403 that blocks
    the CC token from accessing other users' playlists.
    """
    import time as _time
    import base64 as _base64
    import webbrowser
    import threading
    from http.server import HTTPServer, BaseHTTPRequestHandler
    from urllib.parse import urlparse as _urlparse, parse_qs as _parse_qs

    global _spotify_ac_token, _spotify_ac_token_expires

    if not client_id or not client_secret:
        return None

    # Holder for the OAuth code returned by Spotify, signalled via the Event.
    callback_state = {"code": None, "error": None}
    callback_event = threading.Event()

    class _OAuthHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — name mandated by BaseHTTPRequestHandler
            parsed = _urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = _parse_qs(parsed.query)
            code = qs.get("code", [None])[0]
            err = qs.get("error", [None])[0]
            if code:
                callback_state["code"] = code
            if err:
                callback_state["error"] = err
            callback_event.set()
            # Send a friendly HTML response so the user's browser tab shows
            # something useful instead of a blank page.
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if code:
                body = (
                    b"<html><body style='font-family:sans-serif;text-align:center;padding:40px'>"
                    b"<h2 style='color:#1db954'>Spotify login successful</h2>"
                    b"<p>You can close this tab and return to Serato Playlist Automation.</p>"
                    b"</body></html>"
                )
            else:
                # Build a detailed error message explaining common failure causes.
                err_detail = ""
                if err == "invalid_scope":
                    err_detail = (
                        b"<p><b>Invalid scope.</b> The app requested permissions Spotify "
                        b"does not recognise. Please update the app and try again.</p>"
                    )
                else:
                    err_detail = (
                        b"<p>Error: <code>" + (err or "unknown").encode() + b"</code></p>"
                    )
                body = (
                    b"<html><body style='font-family:sans-serif;text-align:center;padding:40px'>"
                    b"<h2 style='color:#e74c3c'>Spotify login failed</h2>"
                    + err_detail +
                    b"<hr style='margin:20px auto;width:300px;border:none;border-top:1px solid #ccc'>"
                    b"<p style='color:#7f8c8d;font-size:14px'>"
                    b"<b>Possible causes:</b><br>"
                    b"&bull; You need a <b>Spotify Premium</b> account to use the Web API<br>"
                    b"&bull; The redirect URI is not configured correctly in the Spotify Developer dashboard<br>"
                    b"&bull; You denied permission to the app<br>"
                    b"&bull; Your Spotify Developer app is not in Development Mode"
                    b"</p>"
                    b"<p>Please close this tab and try again from the app.</p>"
                    b"</body></html>"
                )
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # user closed the tab before we could write — that's fine

        def log_message(self, fmt, *args):  # noqa: A002 — silence default logging
            return

    # Bind the local HTTP server. If port 8888 is already taken (e.g. another
    # app, or a previous run that didn't shut down), give up gracefully.
    try:
        httpd = HTTPServer(("127.0.0.1", _SPOTIFY_AC_PORT), _OAuthHandler)
    except OSError as e:
        logger.warning("SPOTIFY Auth Code: cannot bind port %d: %s", _SPOTIFY_AC_PORT, e)
        return None

    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    try:
        # Build the authorize URL and open the user's browser.
        authorize_url = (
            "https://accounts.spotify.com/authorize"
            f"?response_type=code&client_id={client_id}"
            f"&redirect_uri={_SPOTIFY_AC_REDIRECT_URI}"
            f"&scope={_SPOTIFY_AC_SCOPES}"
        )
        logger.info("SPOTIFY Auth Code: opening browser for user login")
        try:
            webbrowser.open(authorize_url, new=2)
        except Exception as e:
            logger.warning("SPOTIFY Auth Code: cannot open browser: %s", e)

        # Block here until the callback arrives (or timeout).
        if not callback_event.wait(timeout=_SPOTIFY_AC_WAIT_TIMEOUT):
            logger.warning(
                "SPOTIFY Auth Code: timed out after %ds waiting for callback",
                _SPOTIFY_AC_WAIT_TIMEOUT,
            )
            return None

        if callback_state.get("error"):
            logger.warning(
                "SPOTIFY Auth Code: Spotify returned error: %s",
                callback_state["error"],
            )
            return None
        code = callback_state.get("code")
        if not code:
            logger.warning("SPOTIFY Auth Code: callback returned no code")
            return None

        # Exchange the code for an access token.
        creds = f"{client_id}:{client_secret}".encode("utf-8")
        b64 = _base64.b64encode(creds).decode("ascii")
        body = (
            f"grant_type=authorization_code&code={code}"
            f"&redirect_uri={_SPOTIFY_AC_REDIRECT_URI}"
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://accounts.spotify.com/api/token",
            data=body,
            headers={
                "Authorization": f"Basic {b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            resp = urllib.request.urlopen(req, timeout=15)
            data = json.loads(resp.read().decode())
        except Exception as e:
            logger.warning("SPOTIFY Auth Code: token exchange failed: %s", e)
            return None

        token = data.get("access_token")
        expires_in = data.get("expires_in", 3600)
        if not token:
            err = data.get("error") or data.get("error_description") or "no access_token"
            logger.warning("SPOTIFY Auth Code: token exchange returned no token (%s)", err)
            return None

        # Cache the token (60s safety margin handled at read time).
        _spotify_ac_token = token
        _spotify_ac_token_expires = _time.time() + expires_in
        logger.info("SPOTIFY Auth Code: token obtained (expires in %ds)", expires_in)
        return token
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass


def _spotify_auth_code_token(client_id: str, client_secret: str) -> Optional[str]:
    """Return a cached Authorization Code token, or trigger login if none.

    Wrapper around :func:`_spotify_auth_code_login` that first checks the
    cache. Repeated imports within the same session reuse the cached token
    (valid 1 hour) without re-prompting the user.
    """
    import time as _time
    global _spotify_ac_token, _spotify_ac_token_expires
    if _spotify_ac_token and _time.time() < _spotify_ac_token_expires - 60:
        logger.info("SPOTIFY Auth Code: using cached token")
        return _spotify_ac_token
    return _spotify_auth_code_login(client_id, client_secret)


def _spotify_get_total_tracks(token: str, playlist_id: str) -> Optional[int]:
    """Get the total track count for a playlist (1 API call)."""
    api = f"https://api.spotify.com/v1/playlists/{playlist_id}/tracks?limit=1&fields(total)"
    try:
        req = urllib.request.Request(api, headers={"Authorization": f"Bearer {token}"})
        return json.loads(urllib.request.urlopen(req, timeout=15).read().decode()).get("total")
    except Exception:
        return None


def _import_spotify(url: str, config: Optional[dict] = None) -> List[str]:
    """Extract track names from a Spotify playlist.

    Strategy:
      1. Fetch the embed page (urllib) — gets the first ~100 tracks.
      2. If fewer than 100 tracks → we have them all → return immediately.
         NO login, NO browser, NO OAuth — the user is never bothered.
      3. If exactly 100 tracks (the embed cap) → there MIGHT be more:
         a. Try Client Credentials token (if configured) → paginate all.
         b. If CC fails (403 — Development Mode) → try Authorization Code
            login (opens browser ONCE, cached 1h) → paginate all.
         c. If all fail → return the 100 embed tracks.
    """
    logger.info("SPOTIFY IMPORT START: url=%s", url[:80])
    pid_match = re.search(r'playlist/([A-Za-z0-9]+)', url)
    playlist_id = pid_match.group(1) if pid_match else None
    if not playlist_id:
        raise ValueError("URL Spotify non contiene un ID playlist.")

    # --- Step 1: fetch the embed (fast, anonymous, max 100 tracks) ---
    embed_url = url.replace('open.spotify.com/', 'open.spotify.com/embed/')
    embed_url = embed_url.split('?')[0]
    logger.info("SPOTIFY: embed URL: %s", embed_url)
    embed_titles: List[str] = []
    access_token: Optional[str] = None
    try:
        html = _fetch_url(embed_url)
        embed_titles, _total, access_token = _parse_spotify_embed(html)
        logger.info("SPOTIFY: embed parsed: %d titles", len(embed_titles))
    except Exception as e:
        logger.warning("SPOTIFY: embed fetch failed: %s", e)

    # --- Step 2: if < 100 tracks, we have them all — return immediately ---
    if embed_titles and len(embed_titles) < 100:
        logger.info("SPOTIFY IMPORT DONE: %d tracks via embed (< 100, no login needed)", len(embed_titles))
        return embed_titles

    # --- Step 3: exactly 100 (or embed failed) → try to get more ---
    if not embed_titles and not access_token:
        # Embed completely failed — last resort Playwright
        logger.warning("SPOTIFY: embed returned nothing — trying Playwright")
        try:
            pw_tracks = _import_spotify_playwright(url)
            if pw_tracks:
                return pw_tracks
        except Exception as e:
            logger.warning("SPOTIFY: Playwright fallback failed: %s", e)
        raise ValueError(
            "Errore nell'importazione da Spotify.\n\n"
            "Possibili cause:\n"
            "- Playlist privata (deve essere pubblica)\n"
            "- URL non valido\n"
            "- Problema di connessione o firewall"
        )

    logger.info("SPOTIFY: got %d tracks from embed — checking if there are more", len(embed_titles))

    # --- Step 3a: try Client Credentials (if configured) ---
    if config:
        cid = config.get("spotify_client_id", "").strip()
        csec = config.get("spotify_client_secret", "").strip()
        if cid and csec:
            cc_token = _spotify_client_credentials_token(cid, csec)
            if cc_token:
                logger.info("SPOTIFY: trying Web API with CC token")
                try:
                    api_titles = _spotify_webapi_all_tracks(cc_token, playlist_id)
                    if api_titles and len(api_titles) > len(embed_titles):
                        logger.info("SPOTIFY IMPORT DONE: %d tracks via Client Credentials", len(api_titles))
                        return api_titles
                    if api_titles:
                        logger.info("SPOTIFY: CC got %d tracks (same as embed) — no improvement", len(api_titles))
                except Exception as e:
                    logger.warning("SPOTIFY CC Web API FAILED: %s", e)

    # --- Step 3b: CC failed (403 Development Mode) → try Authorization Code ---
    if config:
        cid = config.get("spotify_client_id", "").strip()
        csec = config.get("spotify_client_secret", "").strip()
        if cid and csec:
            logger.info("SPOTIFY: trying Authorization Code login (browser will open)")
            ac_token = _spotify_auth_code_token(cid, csec)
            if ac_token:
                logger.info("SPOTIFY: Auth Code token obtained — calling Web API")
                # DIAGNOSTIC: verify the token works by calling /v1/me (user profile).
                # This tells us if the 403 is a token issue or a playlist-access issue.
                try:
                    me_req = urllib.request.Request(
                        "https://api.spotify.com/v1/me",
                        headers={"Authorization": f"Bearer {ac_token}"},
                    )
                    me_resp = urllib.request.urlopen(me_req, timeout=15)
                    me_data = json.loads(me_resp.read().decode())
                    logger.info("SPOTIFY DIAG: /v1/me OK — user=%s, product=%s",
                                me_data.get("display_name", "?"), me_data.get("product", "?"))
                except urllib.error.HTTPError as me_err:
                    logger.warning("SPOTIFY DIAG: /v1/me failed: HTTP %d — token may be invalid",
                                   me_err.code)
                except Exception as me_e:
                    logger.warning("SPOTIFY DIAG: /v1/me error: %s", me_e)

                # DIAGNOSTIC: try the playlist metadata endpoint (without /tracks)
                # to see if the playlist itself is accessible.
                try:
                    pl_req = urllib.request.Request(
                        f"https://api.spotify.com/v1/playlists/{playlist_id}?fields=name,owner(id),public,tracks(total)",
                        headers={"Authorization": f"Bearer {ac_token}"},
                    )
                    pl_resp = urllib.request.urlopen(pl_req, timeout=15)
                    pl_data = json.loads(pl_resp.read().decode())
                    logger.info("SPOTIFY DIAG: playlist metadata OK — name=%r, owner=%s, public=%s, total=%s",
                                pl_data.get("name"), pl_data.get("owner", {}).get("id"),
                                pl_data.get("public"), pl_data.get("tracks", {}).get("total"))
                except urllib.error.HTTPError as pl_err:
                    logger.warning("SPOTIFY DIAG: playlist metadata failed: HTTP %d — "
                                   "playlist NOT accessible (Development Mode blocks other "
                                   "users' playlists)", pl_err.code)
                except Exception as pl_e:
                    logger.warning("SPOTIFY DIAG: playlist metadata error: %s", pl_e)

                try:
                    api_titles = _spotify_webapi_all_tracks(ac_token, playlist_id)
                    if api_titles:
                        logger.info("SPOTIFY IMPORT DONE: %d tracks via Authorization Code", len(api_titles))
                        return api_titles
                except Exception as e:
                    logger.warning("SPOTIFY Auth Code Web API failed: %s", e)
                    # If BOTH CC and Auth Code got 403, the playlist is not
                    # accessible in Development Mode. Log a clear explanation.
                    logger.error(
                        "SPOTIFY: Both CC and Auth Code tokens got 403. The playlist "
                        "belongs to another user and your Spotify Developer app is in "
                        "Development Mode. Submit a Quota Extension request at "
                        "https://developer.spotify.com/dashboard to access all public "
                        "playlists, OR import a playlist you OWN."
                    )
            else:
                logger.info("SPOTIFY: Auth Code login not completed — using embed tracks")

    # --- Step 3c: all API paths failed → return what we have from embed ---
    if embed_titles:
        logger.info("SPOTIFY IMPORT DONE: %d tracks via embed (LIMITED TO 100)", len(embed_titles))
        return embed_titles

    # --- Last resort: Playwright ---
    try:
        pw_tracks = _import_spotify_playwright(url)
        if pw_tracks:
            return pw_tracks
    except Exception:
        pass

    raise ValueError(
        "Errore nell'importazione da Spotify.\n\n"
        "Possibili cause:\n"
        "- Playlist privata (deve essere pubblica)\n"
        "- URL non valido\n"
        "- Problema di connessione o firewall"
    )


def _spotify_webapi_all_tracks(access_token: str, playlist_id: str) -> List[str]:
    """Paginate the Spotify Web API to get every track in a playlist.

    Uses the anonymous accessToken from the embed page (read-only public
    data). Spotify aggressively rate-limits the anonymous token, so this
    function NEVER waits more than a few seconds on a 429 — if the first
    page is rate-limited it returns [] immediately so the caller falls back
    to the embed trackList (100 tracks). If the first page succeeds but a
    later page is rate-limited, it returns what it has so far (partial, but
    more than the embed alone).
    """
    import time as _time
    api_base = (
        f"https://api.spotify.com/v1/playlists/{playlist_id}/tracks"
        f"?limit=100&fields(total,next,items(track(name,artists(name))))"
    )
    headers = {"Authorization": f"Bearer {access_token}"}
    all_titles: List[str] = []

    def _fetch(url: str, _retries: int = 0) -> Optional[dict]:
        """Fetch one page. Returns None on unrecoverable rate-limit.

        On a 429, waits the Retry-After if it's <= 30s (appropriate for Client
        Credentials tokens, whose 429 waits are typically 1-5s). If
        Retry-After > 30s (the anonymous embed token gets 17h+), gives up
        immediately so the caller falls back to the embed trackList."""
        try:
            req = urllib.request.Request(url, headers=headers)
            return json.loads(urllib.request.urlopen(req, timeout=15).read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = int(e.headers.get("Retry-After", "2"))
                if wait <= 30 and _retries < 3:
                    logger.info("Spotify API 429: waiting %ds (retry %d/3)", wait, _retries + 1)
                    _time.sleep(wait + 1)
                    return _fetch(url, _retries=_retries + 1)
                logger.warning("Spotify API 429 (Retry-After=%ds) — giving up", wait)
                return None
            raise
        except Exception as e:
            logger.warning("Spotify API fetch error: %s", e)
            return None

    # First page — if this is rate-limited (429 with long wait), bail.
    logger.info("SPOTIFY API: fetching first page (offset=0)")
    data = _fetch(api_base + "&offset=0")
    if data is None:
        logger.warning("SPOTIFY API: first page failed (429 or error) — returning []")
        return []  # caller falls back to embed trackList
    total = data.get("total", 0)
    logger.info("SPOTIFY API: first page OK — total=%d, items=%d", total, len(data.get("items", [])))
    for item in data.get("items", []):
        t = item.get("track") or {}
        name = t.get("name", "")
        artists = ", ".join(a.get("name", "") for a in t.get("artists", []) if a.get("name"))
        if name:
            all_titles.append(f"{artists} - {name}" if artists else name)
    logger.info("Spotify Web API page 1: %d items, total=%d", len(all_titles), total)

    # Paginate — the _fetch function now waits patiently on 429 (up to 30s,
    # 3 retries) so Client Credentials tokens can paginate through all pages.
    # If a page is truly unrecoverable (Retry-After > 30s), returns partial.
    offset = 100
    while offset < (total or 0):
        _time.sleep(0.5)
        logger.info("SPOTIFY API: fetching page offset=%d (want up to %d)", offset, total)
        data = _fetch(api_base + f"&offset={offset}")
        if data is None:
            logger.warning("Spotify Web API: returning partial %d/%d tracks (rate-limited)",
                           len(all_titles), total)
            break
        items = data.get("items", [])
        if not items:
            break
        for item in items:
            t = item.get("track") or {}
            name = t.get("name", "")
            artists = ", ".join(a.get("name", "") for a in t.get("artists", []) if a.get("name"))
            if name:
                all_titles.append(f"{artists} - {name}" if artists else name)
        offset += 100

    logger.info("SPOTIFY API: pagination complete — %d/%d tracks", len(all_titles), total)
    return all_titles


def _parse_spotify_embed(html: str) -> Tuple[List[str], Optional[int], Optional[str]]:
    """Parse Spotify embed HTML to extract track info + the anonymous access
    token Spotify embeds for the player.

    Spotify embed JSON structure (current):
      props.pageProps.state.data.entity.trackList[i].title = track name
      props.pageProps.state.data.entity.trackList[i].subtitle = artist name(s)
      props.pageProps.state.settings.session.accessToken = anonymous token
        (read-only public data) that the caller can use with the Spotify Web
        API to paginate EVERY track in the playlist (the embed only server-
        renders the first ~100).

    Returns:
        (titles, total, access_token): titles is the list of "Artist - Song"
        strings; total is the playlist's declared total (often None — Spotify
        removed totalLength from the embed); access_token is the anonymous
        token for the Web API fallback (None if not found).
    """
    titles: List[str] = []
    total: Optional[int] = None
    access_token: Optional[str] = None

    # Method 1: __NEXT_DATA__ JSON — extract via known path
    json_match = re.search(
        r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        html, re.DOTALL
    )
    if json_match:
        try:
            data = json.loads(json_match.group(1))

            # Extract the anonymous accessToken (for the Web API pagination).
            try:
                access_token = data['props']['pageProps']['state']['settings']['session']['accessToken']
            except (KeyError, TypeError):
                pass

            # Direct path: props.pageProps.state.data.entity.trackList
            try:
                entity = data['props']['pageProps']['state']['data']['entity']
                if entity and 'trackList' in entity:
                    # Extract the declared total track count (often absent on
                    # the current embed — Spotify removed totalLength).
                    for _tot_key in ('totalLength', 'trackCount', 'total'):
                        _tot_val = entity.get(_tot_key)
                        if _tot_val is not None:
                            try:
                                total = int(_tot_val)
                            except (TypeError, ValueError):
                                total = None
                            if total is not None:
                                break
                    track_list = entity['trackList']
                    if isinstance(track_list, list) and track_list:
                        for item in track_list:
                            # Spotify embed uses 'title' = song, 'subtitle' = artist
                            song = item.get('title', '')
                            artist = item.get('subtitle', '')
                            if song:
                                if artist:
                                    titles.append(f"{artist} - {song}")
                                else:
                                    titles.append(song)
                        if titles:
                            logger.info(
                                "Spotify trackList: trovati %d brani (total=%s)",
                                len(titles), total
                            )
                            return titles, total, access_token
            except (KeyError, TypeError) as e:
                logger.warning("Spotify direct path failed: %s", e)

            # Fallback: recursive JSON search — total is unknown here.
            tracks = _extract_spotify_tracks_recursive(data)
            if tracks:
                logger.info("Spotify recursive: trovati %d brani", len(tracks))
                return tracks, None, access_token

        except (json.JSONDecodeError, KeyError) as e:
            logger.warning("Spotify __NEXT_DATA__ parse error: %s", e)

    # Method 2: Regex — try title/subtitle pairs (Spotify embed format)
    # Pattern: "title": "SongName", "subtitle": "ArtistName"
    title_sub_pairs = re.findall(
        r'"title"\s*:\s*"([^"]+?)"\s*,\s*"subtitle"\s*:\s*"([^"]+?)"',
        html
    )
    if title_sub_pairs:
        skip_titles = {'Spotify', 'Playlist', 'embed'}
        for song, artist in title_sub_pairs:
            if song and song not in skip_titles:
                titles.append(f"{artist} - {song}")
        if titles:
            logger.info("Spotify regex title/subtitle: trovati %d brani", len(titles))
            return titles, None, access_token

    # Method 3: Regex — try trackName/artistName (older Spotify format)
    track_names = re.findall(r'"trackName"\s*:\s*"([^"]+)"', html)
    artist_names = re.findall(r'"artistName"\s*:\s*"([^"]+)"', html)
    if track_names and artist_names:
        count = min(len(track_names), len(artist_names))
        for i in range(count):
            titles.append(f"{artist_names[i]} - {track_names[i]}")
        if titles:
            logger.info("Spotify regex trackName: trovati %d brani", len(titles))
            return titles, None, access_token

    # Method 4: Last resort — standalone title fields
    all_titles = re.findall(r'"title"\s*:\s*"([^"]+)"', html)
    skip = {'spotify', 'embed', 'playlist', 'home', 'search', 'library',
            'create playlist', 'liked songs', 'your library', 'null', 'Spotify'}
    seen = set()
    for name in all_titles:
        if 3 < len(name) < 150 and name not in skip and name not in seen:
            seen.add(name)
            titles.append(name)

    if not titles:
        raise ValueError(
            "Nessun brano trovato nella playlist Spotify.\n\n"
            "Possibili cause:\n"
            "- Playlist privata\n"
            "- URL non valido\n"
            "- Spotify potrebbe richiedere autenticazione"
        )

    logger.info("Spotify: trovati %d brani", len(titles))
    return titles, None, access_token


def _extract_spotify_tracks_recursive(data, depth=0) -> List[str]:
    """Recursively search for trackList with title/subtitle in Spotify JSON."""
    if depth > 25 or not isinstance(data, (dict, list)):
        return []

    tracks = []

    if isinstance(data, dict):
        # Look for trackList with title/subtitle structure
        if 'trackList' in data:
            track_list = data['trackList']
            if isinstance(track_list, list):
                for item in track_list:
                    if isinstance(item, dict):
                        song = item.get('title', '')
                        artist = item.get('subtitle', '')
                        # Also try name/artists (older format)
                        if not song:
                            song = item.get('name', '')
                        if not artist:
                            artists = item.get('artists', [])
                            if artists and isinstance(artists, list):
                                artist = artists[0].get('name', '') if artists else ''
                        if song:
                            if artist:
                                tracks.append(f"{artist} - {song}")
                            else:
                                tracks.append(song)
                if tracks:
                    return tracks

        # Recurse
        for value in data.values():
            if isinstance(value, (dict, list)):
                tracks.extend(_extract_spotify_tracks_recursive(value, depth + 1))

    elif isinstance(data, list):
        for item in data:
            tracks.extend(_extract_spotify_tracks_recursive(item, depth + 1))

    return tracks


def _import_spotify_playwright(url: str) -> List[str]:
    """Scroll the Spotify embed page with a headless browser to harvest ALL
    tracks (the embed server-renders only the first ~100; the rest are
    lazy-loaded on scroll). Used as a fallback when the fast urllib parse
    returns fewer tracks than the playlist's total count.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ValueError(
            "Per importare playlist Spotify con piu di 100 brani e necessario "
            "Playwright.\n\n"
            "Installa le dipendenze con:\n"
            "    pip install playwright\n"
            "    playwright install chromium\n\n"
            "Oppure installa le dipendenze Amazon (che includono Playwright):\n"
            "    pip install -r requirements-amazon.txt"
        )

    embed_url = url.replace('open.spotify.com/', 'open.spotify.com/embed/')
    embed_url = embed_url.split('?')[0]
    logger.info("Spotify Playwright embed URL: %s", embed_url)

    tracks: List[str] = []
    with sync_playwright() as p:
        browser = None
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            raise ValueError(
                "Impossibile avviare il browser headless di Playwright.\n\n"
                "Esegui una volta:\n"
                "    playwright install chromium\n\n"
                f"Dettaglio errore: {e}"
            )
        try:
            context = browser.new_context(
                user_agent=(
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36 (KHTML, like Gecko) '
                    'Chrome/120.0.0.0 Safari/537.36'
                ),
                viewport={'width': 1280, 'height': 900},
                locale='it-IT',
            )
            page = context.new_page()
            try:
                page.goto(embed_url, wait_until='networkidle', timeout=60000)
            except Exception as e:
                logger.warning("Spotify Playwright goto warning: %s", e)
            page.wait_for_timeout(4000)

            # The embed renders tracks as <li> rows inside a scrollable
            # container. Each row's button has the aria-label
            # "Play <Artist> - <Title>" or "Riproduci <Artist> - <Title>".
            # We scroll the embed's scroll container and harvest unique
            # aria-labels until no new rows appear.
            seen = set()
            ordered: List[str] = []
            no_progress = 0
            prev = 0
            for _ in range(200):
                labels = page.evaluate(
                    """() => {
                        const out = [];
                        // Spotify embed track rows
                        const rows = document.querySelectorAll(
                            '[data-testid="track-list-row"], [role="row"], li[class*="track"], div[class*="TrackRow"]');
                        for (const r of rows) {
                            const btn = r.querySelector('button[aria-label]');
                            if (btn) {
                                const al = btn.getAttribute('aria-label');
                                if (al) out.push(al);
                            }
                        }
                        return out;
                    }"""
                )
                for lbl in labels:
                    key = lbl.strip()
                    if key and key not in seen:
                        seen.add(key)
                        ordered.append(key)
                # Scroll the embed's inner scroll container (and the window).
                page.evaluate(
                    """() => {
                        // find the scrollable container inside the embed
                        const all = document.querySelectorAll('*');
                        let scrolled = false;
                        for (const el of all) {
                            const s = getComputedStyle(el);
                            if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
                                && el.scrollHeight > el.clientHeight + 50) {
                                el.scrollTop += 1200;
                                scrolled = true;
                            }
                        }
                        if (!scrolled) window.scrollBy(0, 1200);
                    }"""
                )
                page.wait_for_timeout(400)
                if len(seen) == prev:
                    no_progress += 1
                    if no_progress >= 12:
                        break
                else:
                    no_progress = 0
                prev = len(seen)

            # Normalise aria-labels: strip leading "Play "/"Riproduci "/etc.
            import re as _re
            for lbl in ordered:
                t = lbl
                # Remove leading action verbs in IT/EN.
                for prefix in ('Riproduci ', 'Play ', 'Anteprima di ', 'Preview '):
                    if t.startswith(prefix):
                        t = t[len(prefix):]
                        break
                t = t.strip()
                if t:
                    tracks.append(t)
        finally:
            browser.close()

    if not tracks:
        raise ValueError(
            "Nessun brano trovato via Playwright (la pagina embed potrebbe "
            "aver cambiato struttura)."
        )
    logger.info("Spotify Playwright: trovati %d brani", len(tracks))
    return tracks


# ------------------------------------------------------------------
# Amazon Music import
# ------------------------------------------------------------------
#
# Amazon Music web (music.amazon.it / music.amazon.com / ...) is a fully
# client-side SPA. The HTML returned by urllib is just a ~11 KB shell with
# a JS bundle reference. The actual playlist contents are loaded
# dynamically by the JS app via XHR calls to
# `https://<region>.web.skill.music.a2z.com/api/showHome` (and friends)
# and then rendered into a virtualized list of <music-image-row> custom
# elements (Web Components with Shadow DOM).
#
# Crucially:
#   - The initial `showHome` JSON response carries the song *title*
#     (`primaryText`) and the album name, but NOT the artist.
#   - The artist name appears only as an attribute `secondary-text-1` on
#     the <music-image-row> element, and only AFTER the row has been
#     scrolled into view (the list is virtualized, so off-screen rows
#     are placeholders without data attributes).
#
# Therefore we MUST render the page with a headless browser, scroll
# through it progressively, and capture each `music-image-row[data-key]`
# element's attributes. Playwright is the only reliable way to do this.

_AMAZON_BROWSERS = ('chromium', 'firefox', 'webkit')


def _import_amazon_music(url: str) -> List[str]:
    """Extract tracks from an Amazon Music URL using a headless browser.

    Supports:
      - user-playlists/<id>
      - playlists/<id>
      - albums/<asin>
      - tracks/<asin>
      - artists/<asin>/<slug>

    Returns a list of ``"artist - title"`` strings (or just ``"title"``
    when the artist is not available).
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ValueError(
            "Per importare da Amazon Music è necessario Playwright.\n\n"
            "Installa le dipendenze con:\n"
            "    pip install playwright\n"
            "    playwright install chromium\n\n"
            "Amazon Music è una web app a caricamento JavaScript, quindi "
            "non può essere letta con urllib come YouTube o Spotify."
        )

    logger.info("Amazon Music URL: %s", url)

    tracks = []
    with sync_playwright() as p:
        browser = None
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            # Common cause: Chromium binary not installed via
            # `playwright install chromium`
            raise ValueError(
                "Impossibile avviare il browser headless di Playwright.\n\n"
                "Esegui una volta:\n"
                "    playwright install chromium\n\n"
                f"Dettaglio errore: {e}"
            )

        try:
            context = browser.new_context(
                user_agent=(
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36 (KHTML, like Gecko) '
                    'Chrome/120.0.0.0 Safari/537.36'
                ),
                viewport={'width': 1280, 'height': 900},
                locale='it-IT',
            )
            page = context.new_page()

            try:
                page.goto(url, wait_until='networkidle', timeout=60000)
            except Exception as e:
                logger.warning("Amazon Music goto warning: %s", e)

            # Give the SPA time to bootstrap and make its initial API calls.
            page.wait_for_timeout(5000)

            # Progressive scroll: the <music-image-row> list is virtualized,
            # so only rows that have been scrolled into view have the
            # `data-key`, `primary-text`, `secondary-text-1` attributes
            # we need. We scroll the window AND any internal scrollable
            # containers, capturing unique rows as they appear.
            all_tracks = {}
            no_progress = 0
            prev_count = 0

            for i in range(120):
                rows = page.evaluate(
                    """() => {
                        const out = [];
                        const rows = document.querySelectorAll('music-image-row[data-key]');
                        for (const r of rows) {
                            out.push({
                                dk: r.getAttribute('data-key'),
                                primary: r.getAttribute('primary-text'),
                                secondary1: r.getAttribute('secondary-text-1'),
                                secondary2: r.getAttribute('secondary-text-2'),
                            });
                        }
                        return out;
                    }"""
                )
                for r in rows:
                    if r.get('dk') and r['dk'] not in all_tracks:
                        all_tracks[r['dk']] = r

                # Scroll the window
                page.evaluate("window.scrollBy(0, 1500)")
                # Also scroll any internal scrollable containers
                page.evaluate(
                    """() => {
                        const all = document.querySelectorAll('*');
                        for (const el of all) {
                            const s = getComputedStyle(el);
                            if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
                                && el.scrollHeight > el.clientHeight + 100) {
                                el.scrollTop += 1500;
                            }
                        }
                    }"""
                )
                page.wait_for_timeout(500)

                if len(all_tracks) == prev_count:
                    no_progress += 1
                    if no_progress >= 10:
                        break
                else:
                    no_progress = 0
                prev_count = len(all_tracks)

            # Final capture after the last scroll
            rows = page.evaluate(
                """() => {
                    const out = [];
                    const rows = document.querySelectorAll('music-image-row[data-key]');
                    for (const r of rows) {
                        out.push({
                            dk: r.getAttribute('data-key'),
                            primary: r.getAttribute('primary-text'),
                            secondary1: r.getAttribute('secondary-text-1'),
                        });
                    }
                    return out;
                }"""
            )
            for r in rows:
                if r.get('dk') and r['dk'] not in all_tracks:
                    all_tracks[r['dk']] = r

            logger.info("Amazon Music: acquisite %d righe uniche", len(all_tracks))

            # Preserve discovery order (the dict is insertion-ordered, which
            # matches the order in which rows became visible during scrolling —
            # but we want playlist order, so we sort by the numeric part of
            # `data-key` if present, otherwise by insertion order).
            #
            # The `data-key` attribute looks like: "<Title><Artist><Album><Index>"
            # where <Index> is the 1-based position in the playlist. We can't
            # reliably parse it because title/artist aren't delimited. Instead,
            # we re-fetch the rows in DOM order, which is the playlist order
            # once everything has been rendered.
            #
            # However: due to virtualization, not all rows are in the DOM at
            # once. We rely on the captured dict; for typical playlists (≤200
            # tracks) the iteration above captures every row at least once.
            #
            # To preserve order, we re-scroll to top and scroll down once more,
            # this time recording the order in which we first see each data-key.
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(800)

            ordered_keys = []
            seen = set()
            no_progress = 0
            prev_seen = 0
            for i in range(120):
                rows = page.evaluate(
                    """() => {
                        const out = [];
                        const rows = document.querySelectorAll('music-image-row[data-key]');
                        for (const r of rows) {
                            out.push(r.getAttribute('data-key'));
                        }
                        return out;
                    }"""
                )
                for dk in rows:
                    if dk and dk not in seen:
                        seen.add(dk)
                        ordered_keys.append(dk)

                page.evaluate("window.scrollBy(0, 1500)")
                page.evaluate(
                    """() => {
                        const all = document.querySelectorAll('*');
                        for (const el of all) {
                            const s = getComputedStyle(el);
                            if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
                                && el.scrollHeight > el.clientHeight + 100) {
                                el.scrollTop += 1500;
                            }
                        }
                    }"""
                )
                page.wait_for_timeout(500)

                if len(seen) == prev_seen:
                    no_progress += 1
                    if no_progress >= 10:
                        break
                else:
                    no_progress = 0
                prev_seen = len(seen)

            # Fallback: if the ordered pass didn't capture all keys (rare),
            # append the missing ones at the end in arbitrary order.
            for dk in all_tracks.keys():
                if dk not in seen:
                    ordered_keys.append(dk)

            # Build the final list in playlist order
            for dk in ordered_keys:
                r = all_tracks.get(dk)
                if not r:
                    continue
                primary = (r.get('primary') or '').strip()
                artist = (r.get('secondary1') or '').strip()
                if not primary:
                    continue
                if artist:
                    tracks.append(f"{artist} - {primary}")
                else:
                    tracks.append(primary)
        finally:
            browser.close()

    if not tracks:
        raise ValueError(
            "Nessun brano trovato nella pagina Amazon Music.\n\n"
            "Possibili cause:\n"
            "- Playlist privata (deve essere pubblica)\n"
            "- URL non valido\n"
            "- La playlist è vuota\n"
            "- Problema di connessione o regione non supportata"
        )

    logger.info("Amazon Music: trovati %d brani", len(tracks))
    return tracks

