#!/usr/bin/env python3
"""
media-mcp v2 — MCP server for driving an *arr media stack.

v2 adds:
  * Curated quality-profile allow-list (ALLOWED_QUALITY_PROFILES) so the agent
    picks quality BY NAME from a set you approve — e.g. "1080p", "4k".
  * list_quality_profiles() so the agent can see the allowed options.
  * quality (name string) argument on request_movie / request_show.
  * cancel_download() — removes an item from the Radarr/Sonarr queue AND
    deletes it from qBittorrent / SABnzbd, so "cancel that" is a real tool.

Tools:
  search_tmdb, find_movie, find_show           (read — disambiguation)
  list_quality_profiles                        (read — allowed profiles)
  request_movie, request_show                  (WRITE — gate for approval)
  download_status                              (read — merged progress)
  cancel_download                              (WRITE — gate for approval)
  refresh_jellyfin                             (read* — library scan)

Transport: streamable HTTP. Config via environment (.env). See .env.example.
"""

from __future__ import annotations

import os
import asyncio
from typing import Any, Optional

import httpx
from fastmcp import FastMCP


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()

RADARR_URL = _env("RADARR_URL").rstrip("/")
RADARR_API_KEY = _env("RADARR_API_KEY")
SONARR_URL = _env("SONARR_URL").rstrip("/")
SONARR_API_KEY = _env("SONARR_API_KEY")
QBIT_URL = _env("QBIT_URL").rstrip("/")
QBIT_USER = _env("QBIT_USER")
QBIT_PASS = _env("QBIT_PASS")
SAB_URL = _env("SAB_URL").rstrip("/")
SAB_API_KEY = _env("SAB_API_KEY")
JELLYFIN_URL = _env("JELLYFIN_URL").rstrip("/")
JELLYFIN_API_KEY = _env("JELLYFIN_API_KEY")
TMDB_API_KEY = _env("TMDB_API_KEY")
TVDB_API_KEY = _env("TVDB_API_KEY")

RADARR_QUALITY_PROFILE_ID = _env("RADARR_QUALITY_PROFILE_ID")
RADARR_ROOT_FOLDER = _env("RADARR_ROOT_FOLDER")
SONARR_QUALITY_PROFILE_ID = _env("SONARR_QUALITY_PROFILE_ID")
SONARR_ROOT_FOLDER = _env("SONARR_ROOT_FOLDER")

# Comma-separated profile NAMES the agent may choose from. Blank = allow all.
ALLOWED_QUALITY_PROFILES = [
    p.strip() for p in _env("ALLOWED_QUALITY_PROFILES").split(",") if p.strip()
]

HTTP_TIMEOUT = float(_env("HTTP_TIMEOUT", "30"))
mcp = FastMCP("media-mcp")


async def _arr_get(base, key, path, params=None):
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.get(f"{base}/api/v3/{path}",
                        headers={"X-Api-Key": key}, params=params or {})
        r.raise_for_status()
        return r.json()

async def _arr_post(base, key, path, body):
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.post(f"{base}/api/v3/{path}",
                         headers={"X-Api-Key": key}, json=body)
        r.raise_for_status()
        return r.json() if r.content else {}

async def _arr_delete(base, key, path, params=None):
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.delete(f"{base}/api/v3/{path}",
                           headers={"X-Api-Key": key}, params=params or {})
        r.raise_for_status()
        return {"deleted": True}

async def _arr_put(base, key, path, body):
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.put(f"{base}/api/v3/{path}",
                        headers={"X-Api-Key": key}, json=body)
        r.raise_for_status()
        return r.json() if r.content else {}


_QUALITY_ALIASES = {
    "1080p": "1080", "1080": "1080", "fhd": "1080", "hd": "1080",
    "4k": "ultra", "uhd": "ultra", "2160p": "ultra", "2160": "ultra",
    "720p": "720", "720": "720",
    "any": "any", "best": "ultra", "sd": "sd",
}

async def _resolve_profile_id(base, key, quality, default_id):
    profiles = await _arr_get(base, key, "qualityprofile")
    by_name = {p["name"]: p["id"] for p in profiles}
    allowed = ALLOWED_QUALITY_PROFILES or list(by_name.keys())
    allowed_present = [n for n in allowed if n in by_name]
    if not quality:
        if default_id:
            return int(default_id), None
        if allowed_present:
            return by_name[allowed_present[0]], None
        return (profiles[0]["id"] if profiles else 1), None
    q = quality.strip().lower()
    for name in allowed_present:
        if name.lower() == q:
            return by_name[name], None
    frag = _QUALITY_ALIASES.get(q, q)
    for name in allowed_present:
        if frag in name.lower():
            return by_name[name], None
    return 0, (f"Quality '{quality}' not found in allowed profiles "
               f"{allowed_present}. Use list_quality_profiles to see options.")

async def _pick_root(base, key, root):
    if root:
        return root
    roots = await _arr_get(base, key, "rootfolder")
    return roots[0]["path"] if roots else ""


_qbit_cookie: Optional[str] = None

async def _qbit_login():
    global _qbit_cookie
    if not (QBIT_URL and QBIT_USER):
        return None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.post(f"{QBIT_URL}/api/v2/auth/login",
                         data={"username": QBIT_USER, "password": QBIT_PASS},
                         headers={"Referer": QBIT_URL})
        if r.status_code == 200 and "SID" in r.cookies:
            _qbit_cookie = r.cookies["SID"]
            return _qbit_cookie
    return None

async def _qbit_torrents():
    global _qbit_cookie
    if not QBIT_URL:
        return []
    if _qbit_cookie is None:
        await _qbit_login()
    if _qbit_cookie is None:
        return []
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.get(f"{QBIT_URL}/api/v2/torrents/info",
                        cookies={"SID": _qbit_cookie})
        if r.status_code == 403:
            await _qbit_login()
            if _qbit_cookie:
                r = await c.get(f"{QBIT_URL}/api/v2/torrents/info",
                                cookies={"SID": _qbit_cookie})
        r.raise_for_status()
        return r.json()

async def _qbit_delete(torrent_hash, delete_files=True):
    global _qbit_cookie
    if _qbit_cookie is None:
        await _qbit_login()
    if _qbit_cookie is None:
        return False
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.post(f"{QBIT_URL}/api/v2/torrents/delete",
                         data={"hashes": torrent_hash,
                               "deleteFiles": "true" if delete_files else "false"},
                         cookies={"SID": _qbit_cookie})
        return r.status_code == 200


async def _sab_queue():
    if not (SAB_URL and SAB_API_KEY):
        return []
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.get(f"{SAB_URL}/api",
                        params={"mode": "queue", "output": "json",
                                "apikey": SAB_API_KEY})
        r.raise_for_status()
        return r.json().get("queue", {}).get("slots", [])

async def _sab_delete(nzo_id, delete_files=True):
    if not (SAB_URL and SAB_API_KEY):
        return False
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.get(f"{SAB_URL}/api",
                        params={"mode": "queue", "name": "delete", "value": nzo_id,
                                "del_files": "1" if delete_files else "0",
                                "output": "json", "apikey": SAB_API_KEY})
        r.raise_for_status()
        return r.json().get("status", False)


def _fmt_bytes(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PB"

def _fmt_eta(s):
    s = int(s)
    if s <= 0 or s >= 8640000:
        return "unknown"
    h, rem = divmod(s, 3600); m, sec = divmod(rem, 60)
    return f"{h}h {m}m" if h else (f"{m}m {sec}s" if m else f"{sec}s")

def _sab_bytes(mb_str):
    """SAB returns sizes as MB in string fields (e.g. mb='835.8'). Convert to
    bytes for uniform formatting; fall back to 0 on parse failure."""
    try:
        return float(mb_str) * 1024 * 1024
    except (TypeError, ValueError):
        return 0.0

def _sab_eta(timeleft):
    """SAB timeleft is 'HH:MM:SS' (or '0:00:00'). Convert to a friendly string."""
    if not timeleft or timeleft in ("0:00:00", "00:00:00"):
        return "unknown"
    parts = str(timeleft).split(":")
    try:
        if len(parts) == 3:
            h, m, s = (int(p) for p in parts)
            return f"{h}h {m}m" if h else (f"{m}m {s}s" if m else f"{s}s")
    except ValueError:
        pass
    return str(timeleft)


@mcp.tool()
async def search_tmdb(query: str) -> list[dict]:
    """Search TMDB for MOVIES matching a title; return candidates with tmdb_id,
    year, and overview for disambiguation. Use first when a movie request is
    vague, then request_movie with the confirmed tmdb_id."""
    if not TMDB_API_KEY:
        return [{"error": "TMDB_API_KEY not configured"}]
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.get("https://api.themoviedb.org/3/search/movie",
                        params={"api_key": TMDB_API_KEY, "query": query})
        r.raise_for_status()
        results = r.json().get("results", [])
    return [{"tmdb_id": m["id"], "title": m.get("title"),
             "year": (m.get("release_date") or "????")[:4],
             "overview": (m.get("overview") or "")[:240]} for m in results[:8]]


@mcp.tool()
async def find_movie(term: str) -> list[dict]:
    """Look up a movie via Radarr (TMDB-backed). Returns candidates with
    tmdb_id, year, and whether it's already in Radarr."""
    if not (RADARR_URL and RADARR_API_KEY):
        return [{"error": "Radarr not configured"}]
    results = await _arr_get(RADARR_URL, RADARR_API_KEY, "movie/lookup",
                             {"term": term})
    return [{"tmdb_id": m.get("tmdbId"), "title": m.get("title"),
             "year": m.get("year"), "already_in_radarr": bool(m.get("id")),
             "overview": (m.get("overview") or "")[:240]} for m in results[:8]]


@mcp.tool()
async def find_show(term: str) -> list[dict]:
    """Look up a TV SHOW via Sonarr (TVDB-backed). Returns candidates with
    tvdb_id (needed by request_show), year, and whether it's already in Sonarr."""
    if not (SONARR_URL and SONARR_API_KEY):
        return [{"error": "Sonarr not configured"}]
    results = await _arr_get(SONARR_URL, SONARR_API_KEY, "series/lookup",
                             {"term": term})
    return [{"tvdb_id": s.get("tvdbId"), "title": s.get("title"),
             "year": s.get("year"), "already_in_sonarr": bool(s.get("id")),
             "overview": (s.get("overview") or "")[:240]} for s in results[:8]]


@mcp.tool()
async def list_quality_profiles(service: str = "radarr") -> dict:
    """List the ALLOWED quality profiles the agent may choose from, for either
    'radarr' (movies) or 'sonarr' (tv). Use this to pick a quality by name
    before requesting. Only profiles on the server's allow-list are shown."""
    if service.lower().startswith("son"):
        base, key, default_id = SONARR_URL, SONARR_API_KEY, SONARR_QUALITY_PROFILE_ID
        svc = "sonarr"
    else:
        base, key, default_id = RADARR_URL, RADARR_API_KEY, RADARR_QUALITY_PROFILE_ID
        svc = "radarr"
    if not (base and key):
        return {"error": f"{service} not configured"}
    profiles = await _arr_get(base, key, "qualityprofile")
    by_id = {p["id"]: p["name"] for p in profiles}
    by_name = {p["name"]: p["id"] for p in profiles}
    allowed = ALLOWED_QUALITY_PROFILES or list(by_name.keys())
    allowed_present = [n for n in allowed if n in by_name]
    return {"service": svc, "allowed_profiles": allowed_present,
            "default": by_id.get(int(default_id)) if default_id else
                       (allowed_present[0] if allowed_present else None),
            "hint": "Pass one of these names (or an alias like '1080p'/'4k') as "
                    "the `quality` arg to request_movie/request_show."}


@mcp.tool()
async def request_movie(tmdb_id: int, quality: Optional[str] = None) -> dict:
    """Add a movie to Radarr by TMDB ID and trigger a search. WRITE ACTION.
    Confirm the title first via search_tmdb/find_movie. `quality` is an allowed
    profile NAME (e.g. 'HD-1080p') or alias ('1080p','4k'); omit for the server
    default. Refused if the quality isn't on the allow-list."""
    if not (RADARR_URL and RADARR_API_KEY):
        return {"error": "Radarr not configured"}
    lookup = await _arr_get(RADARR_URL, RADARR_API_KEY, "movie/lookup/tmdb",
                            {"tmdbId": tmdb_id})
    movie = lookup if isinstance(lookup, dict) else (lookup[0] if lookup else None)
    if not movie:
        return {"error": f"No movie found for tmdb_id {tmdb_id}"}
    if movie.get("id"):
        return {"status": "already_in_radarr", "title": movie.get("title")}
    qp, err = await _resolve_profile_id(RADARR_URL, RADARR_API_KEY, quality,
                                        RADARR_QUALITY_PROFILE_ID)
    if err:
        return {"error": err}
    root = await _pick_root(RADARR_URL, RADARR_API_KEY, RADARR_ROOT_FOLDER)
    body = {"title": movie["title"], "tmdbId": tmdb_id, "year": movie.get("year"),
            "qualityProfileId": qp, "rootFolderPath": root, "monitored": True,
            "minimumAvailability": "released",
            "addOptions": {"searchForMovie": True},
            "images": movie.get("images", []), "titleSlug": movie.get("titleSlug")}
    added = await _arr_post(RADARR_URL, RADARR_API_KEY, "movie", body)
    return {"status": "requested", "title": added.get("title"),
            "year": added.get("year"), "tmdb_id": tmdb_id,
            "quality_profile_id": qp, "quality_requested": quality or "default",
            "root_folder": root, "message": "Added to Radarr; search triggered."}


@mcp.tool()
async def request_show(tvdb_id: int, quality: Optional[str] = None,
                       monitor: str = "all",
                       seasons: Optional[list[int]] = None) -> dict:
    """Add a TV show to Sonarr by TVDB ID and trigger a search. WRITE ACTION.
    Confirm via find_show first. `quality` is an allowed profile name/alias.

    Monitoring — two ways:
      * `monitor` (preset): 'all' | 'future' | 'firstSeason' | 'none'.
      * `seasons` (specific): a list of season numbers to monitor, e.g. [1, 2]
        for only the first two seasons of a long show (storage-conscious). When
        `seasons` is given it OVERRIDES `monitor`: the show is added, only those
        seasons are monitored, and only they are searched. Season 0 = specials.

    Use `seasons` when the user wants a subset (e.g. 'just seasons 1-2 of a
    20-season show'); use `monitor` for the whole-show presets."""
    if not (SONARR_URL and SONARR_API_KEY):
        return {"error": "Sonarr not configured"}
    lookup = await _arr_get(SONARR_URL, SONARR_API_KEY, "series/lookup",
                            {"term": f"tvdb:{tvdb_id}"})
    if not lookup:
        return {"error": f"No show found for tvdb_id {tvdb_id}"}
    show = lookup[0]
    if show.get("id"):
        return {"status": "already_in_sonarr", "title": show.get("title"),
                "hint": "Use set_season_monitoring to change which seasons are "
                        "monitored on a show already in Sonarr."}
    qp, err = await _resolve_profile_id(SONARR_URL, SONARR_API_KEY, quality,
                                        SONARR_QUALITY_PROFILE_ID)
    if err:
        return {"error": err}
    root = await _pick_root(SONARR_URL, SONARR_API_KEY, SONARR_ROOT_FOLDER)

    if seasons:
        # Specific-season mode: add with nothing monitored, set the chosen
        # seasons, then search only those.
        want = set(seasons)
        season_list = [{"seasonNumber": s.get("seasonNumber"),
                        "monitored": s.get("seasonNumber") in want}
                       for s in show.get("seasons", [])]
        body = {"title": show["title"], "tvdbId": tvdb_id,
                "qualityProfileId": qp, "rootFolderPath": root,
                "monitored": True, "seasonFolder": True,
                "addOptions": {"monitor": "none",
                               "searchForMissingEpisodes": False},
                "images": show.get("images", []),
                "titleSlug": show.get("titleSlug"),
                "seasons": season_list}
        added = await _arr_post(SONARR_URL, SONARR_API_KEY, "series", body)
        matched = sorted(s["seasonNumber"] for s in season_list
                         if s["monitored"])
        # trigger a search for just the monitored seasons
        if added.get("id") and matched:
            for sn in matched:
                try:
                    await _arr_post(SONARR_URL, SONARR_API_KEY, "command",
                                    {"name": "SeasonSearch",
                                     "seriesId": added["id"], "seasonNumber": sn})
                except Exception:
                    pass
        return {"status": "requested", "title": added.get("title"),
                "tvdb_id": tvdb_id, "quality_profile_id": qp,
                "quality_requested": quality or "default",
                "monitored_seasons": matched,
                "message": f"Added to Sonarr; monitoring seasons {matched} and "
                           f"searching only those."}

    # Preset mode (whole-show)
    body = {"title": show["title"], "tvdbId": tvdb_id, "qualityProfileId": qp,
            "rootFolderPath": root, "monitored": True, "seasonFolder": True,
            "addOptions": {"monitor": monitor, "searchForMissingEpisodes": True},
            "images": show.get("images", []), "titleSlug": show.get("titleSlug"),
            "seasons": show.get("seasons", [])}
    added = await _arr_post(SONARR_URL, SONARR_API_KEY, "series", body)
    return {"status": "requested", "title": added.get("title"),
            "tvdb_id": tvdb_id, "quality_profile_id": qp,
            "quality_requested": quality or "default", "monitor": monitor,
            "message": "Added to Sonarr; search triggered."}


@mcp.tool()
async def set_season_monitoring(title: str, seasons: list[int],
                                search: bool = True) -> dict:
    """Adjust which seasons are monitored on a show ALREADY in Sonarr, then
    optionally search the newly-monitored ones. WRITE ACTION. `seasons` is the
    complete list of season numbers that should end up MONITORED — any season
    not in the list is set unmonitored. e.g. seasons=[1,2] keeps only the first
    two seasons monitored; seasons=[1,2,3] adds season 3 to an existing 1-2.
    Use to grab more seasons of a show you partly have, or to stop monitoring
    seasons for storage. `search` (default True) kicks off a search for seasons
    that are monitored and not yet complete. Season 0 = specials."""
    if not (SONARR_URL and SONARR_API_KEY):
        return {"error": "Sonarr not configured"}
    series_all = await _arr_get(SONARR_URL, SONARR_API_KEY, "series")
    match = next((s for s in series_all
                  if title.lower() in (s.get("title") or "").lower()), None)
    if not match:
        return {"error": f"'{title}' is not in Sonarr's library. Use "
                         f"request_show to add it first."}
    want = set(seasons)
    newly = []
    for s in match.get("seasons", []):
        sn = s.get("seasonNumber")
        was = s.get("monitored", False)
        now = sn in want
        s["monitored"] = now
        if now and not was:
            newly.append(sn)
    updated = await _arr_put(SONARR_URL, SONARR_API_KEY,
                             f"series/{match['id']}", match)
    result = {"status": "updated", "title": match.get("title"),
              "monitored_seasons": sorted(want),
              "newly_monitored": sorted(newly)}
    if search and newly:
        for sn in newly:
            try:
                await _arr_post(SONARR_URL, SONARR_API_KEY, "command",
                                {"name": "SeasonSearch",
                                 "seriesId": match["id"], "seasonNumber": sn})
            except Exception as e:
                result.setdefault("search_errors", []).append(f"S{sn}: {e}")
        result["message"] = (f"Now monitoring seasons {sorted(want)}; searching "
                             f"newly-added seasons {sorted(newly)}.")
    else:
        result["message"] = f"Now monitoring seasons {sorted(want)}."
    return result


@mcp.tool()
async def search_library(title: str, service: str = "radarr",
                         season: Optional[int] = None) -> dict:
    """Trigger a fresh SEARCH for content ALREADY in the library — for grabbing
    missing files or upgrading an existing one. WRITE ACTION. This is different
    from request_movie/request_show (which ADD new titles): use this when a
    title is already in Radarr/Sonarr and you want to (re)search for it.

    Movies (service='radarr'): re-searches the movie — grabs it if it has no
    file, or looks for an upgrade per the quality profile. Radarr MoviesSearch.

    TV (service='sonarr'): searches for MISSING episodes of the show. With
    `season` set, searches only that season (SeasonSearch); without it, searches
    all missing monitored episodes across the show (the 'fill the backlog'
    case). Only monitored episodes/seasons are grabbed — set monitoring first
    with set_season_monitoring if needed.

    Confirm the title is in the library first (get_library_info). Read-only on
    metadata but triggers downloads, so it's approval-gated."""
    if service.lower().startswith("son"):
        base, key, svc = SONARR_URL, SONARR_API_KEY, "sonarr"
    else:
        base, key, svc = RADARR_URL, RADARR_API_KEY, "radarr"
    if not (base and key):
        return {"error": f"{service} not configured"}

    if svc == "radarr":
        movies = await _arr_get(base, key, "movie")
        match = next((m for m in movies
                      if title.lower() in (m.get("title") or "").lower()), None)
        if not match:
            return {"error": f"'{title}' is not in Radarr. Use request_movie "
                             f"to add it first."}
        await _arr_post(base, key, "command",
                        {"name": "MoviesSearch", "movieIds": [match["id"]]})
        return {"status": "search_triggered", "title": match.get("title"),
                "service": "radarr", "has_file": match.get("hasFile", False),
                "message": ("Re-search triggered. Radarr will look for a release "
                            + ("(upgrade)." if match.get("hasFile")
                               else "to grab the missing file.")),
                "monitored": match.get("monitored"),
                "note": (None if match.get("monitored")
                         else "Movie is UNMONITORED — Radarr may not grab it. "
                              "Consider monitoring it first.")}
    else:
        series_all = await _arr_get(base, key, "series")
        match = next((s for s in series_all
                      if title.lower() in (s.get("title") or "").lower()), None)
        if not match:
            return {"error": f"'{title}' is not in Sonarr. Use request_show "
                             f"to add it first."}
        if season is not None:
            await _arr_post(base, key, "command",
                            {"name": "SeasonSearch", "seriesId": match["id"],
                             "seasonNumber": season})
            scope = f"season {season}"
        else:
            await _arr_post(base, key, "command",
                            {"name": "MissingEpisodeSearch",
                             "seriesId": match["id"]})
            scope = "all missing monitored episodes"
        stats = match.get("statistics") or {}
        return {"status": "search_triggered", "title": match.get("title"),
                "service": "sonarr", "scope": scope,
                "episodes_on_disk": stats.get("episodeFileCount"),
                "total_episodes": stats.get("totalEpisodeCount"),
                "message": f"Search triggered for {scope}. Only MONITORED "
                           f"episodes will be grabbed — use set_season_monitoring "
                           f"first if the seasons you want aren't monitored yet."}


@mcp.tool()
async def download_status(limit: int = 15, verbose: bool = False) -> dict:
    """Report current download progress, pre-formatted for direct display — no
    parsing needed. Returns a flat `downloads` list where every item has the
    SAME fields (name, percent, size, size_left, speed, eta, state, client),
    plus a `summary` with a ready-to-show line and totals. Render `downloads`
    directly as a table; do NOT re-parse or call code execution on it.

    The output is deliberately bounded so it never overflows: at most `limit`
    items are returned (default 15), sorted by most-complete first; if there are
    more, `summary.line` says how many are hidden. Set `verbose=True` only if
    the user explicitly wants the full untruncated list AND per-item ids. For
    cancellation, call with verbose=True to get each item's download_id+client.
    Read-only."""

    raw: list[dict] = []
    errors: list[str] = []

    def item(name, percent, size_b, left_b, speed_b, eta, state, client, did):
        d = {
            "name": name,
            "percent": round(float(percent), 1),
            "size": _fmt_bytes(size_b),
            "size_left": _fmt_bytes(left_b),
            "speed": (_fmt_bytes(speed_b) + "/s") if speed_b else "—",
            "eta": eta,
            "state": state,
            "client": client,
        }
        if verbose:
            d["download_id"] = did
        return d

    # --- qBittorrent (torrents) ---
    try:
        for t in await _qbit_torrents():
            if t.get("state") in ("uploading", "stalledUP", "pausedUP") and \
               t.get("progress", 0) >= 1.0:
                continue
            size = t.get("size", 0)
            prog = t.get("progress", 0)
            raw.append(item(t.get("name"), prog * 100, size, size * (1 - prog),
                            t.get("dlspeed", 0), _fmt_eta(t.get("eta", 0)),
                            t.get("state"), "qbittorrent", t.get("hash")))
    except Exception as e:
        errors.append(f"qbittorrent: {e}")

    # --- SABnzbd (usenet) ---
    try:
        for s in await _sab_queue():
            raw.append(item(s.get("filename"), s.get("percentage", 0),
                            _sab_bytes(s.get("mb")), _sab_bytes(s.get("mbleft")),
                            0, _sab_eta(s.get("timeleft")), s.get("status"),
                            "sabnzbd", s.get("nzo_id")))
    except Exception as e:
        errors.append(f"sabnzbd: {e}")

    total = len(raw)
    # sort most-complete first so the visible slice is the nearly-done ones
    raw.sort(key=lambda d: d["percent"], reverse=True)
    shown = raw[:max(1, limit)]
    hidden = total - len(shown)

    if total == 0:
        line = "Nothing is downloading right now — all queues are clear."
    elif hidden > 0:
        line = (f"{total} items downloading; showing the {len(shown)} closest to "
                f"done ({hidden} more not shown — raise `limit` or ask for a "
                f"specific title).")
    else:
        line = f"{total} item(s) downloading across all clients."

    result = {
        "downloads": shown,
        "summary": {
            "line": line,
            "active_downloads": total,
            "shown": len(shown),
            "hidden": hidden,
            "errors": errors,
        },
    }
    return result


@mcp.tool()
async def cancel_download(download_id: str, client: str,
                          delete_files: bool = True,
                          blocklist: bool = True,
                          forget: bool = False) -> dict:
    """Cancel/remove an active download. WRITE ACTION. Use the `download_id` and
    `client` from download_status: torrent -> hash + client='qbittorrent';
    usenet -> nzo_id + client='sabnzbd'.

    This removes the download from the client AND from the Radarr/Sonarr queue.
    Two behaviors control what happens next:

      blocklist (default True): blocklist this specific release so Radarr/Sonarr
        will NOT re-grab the same bad release, but WILL keep the movie/show
        monitored and search for a DIFFERENT (better) release. This is the
        normal "wrong release, find a better one" cancel — e.g. cancelling a
        4K remux so a 1080p copy gets grabbed instead.

      forget (default False): also UNMONITOR the movie/show in Radarr/Sonarr so
        the watchdog stops wanting it entirely — the true "never mind, forget
        this" cancel. The library entry stays but nothing will be re-grabbed.
        Set forget=True only when the user wants to abandon the title, not just
        swap releases.

    `delete_files` removes partial data (default True). Confirm the item via
    download_status first."""
    result: dict[str, Any] = {"download_id": download_id, "client": client,
                              "blocklist": blocklist, "forget": forget}

    # 1) Remove from the download client
    cl = client.lower()
    if cl.startswith("qbit") or cl == "torrent":
        result["client_removed"] = await _qbit_delete(download_id, delete_files)
    elif cl.startswith("sab") or cl == "usenet":
        result["client_removed"] = bool(await _sab_delete(download_id, delete_files))
    else:
        return {"error": f"Unknown client '{client}'. Use 'qbittorrent' or 'sabnzbd'."}

    # 2) Remove the matching *arr queue entry (blocklisting the release if asked),
    #    and capture which movie/series it belonged to for optional unmonitor.
    removed_from = []
    forgotten = []
    for base, key, label in ((RADARR_URL, RADARR_API_KEY, "radarr"),
                             (SONARR_URL, SONARR_API_KEY, "sonarr")):
        if not (base and key):
            continue
        try:
            data = await _arr_get(base, key, "queue",
                                  {"pageSize": 100, "includeMovie": "true",
                                   "includeSeries": "true"})
            items = data.get("records", data if isinstance(data, list) else [])
            for it in items:
                if (it.get("downloadId") or "").lower() != download_id.lower():
                    continue
                # remove from queue; blocklist the release so it isn't re-grabbed
                await _arr_delete(base, key, f"queue/{it['id']}",
                                  {"removeFromClient": "false",
                                   "blocklist": "true" if blocklist else "false"})
                removed_from.append(label)

                # 3) optional: forget the title entirely (unmonitor)
                if forget:
                    try:
                        if label == "radarr" and it.get("movieId"):
                            mid = it["movieId"]
                            movie = await _arr_get(base, key, f"movie/{mid}")
                            movie["monitored"] = False
                            await _arr_put(base, key, f"movie/{mid}", movie)
                            forgotten.append(f"radarr:{movie.get('title')}")
                        elif label == "sonarr" and it.get("seriesId"):
                            sid = it["seriesId"]
                            series = await _arr_get(base, key, f"series/{sid}")
                            series["monitored"] = False
                            await _arr_put(base, key, f"series/{sid}", series)
                            forgotten.append(f"sonarr:{series.get('title')}")
                    except Exception as e:
                        result[f"{label}_unmonitor_error"] = str(e)
        except Exception as e:
            result[f"{label}_queue_error"] = str(e)

    result["arr_queue_removed_from"] = removed_from
    if forget:
        result["unmonitored"] = forgotten

    if not result.get("client_removed"):
        result["message"] = "Client removal may have failed — check status."
    elif forget:
        result["message"] = ("Cancelled and forgotten — title unmonitored, "
                             "nothing will be re-grabbed.")
    elif blocklist:
        result["message"] = ("Cancelled and release blocklisted — Radarr/Sonarr "
                             "will search for a different release since the title "
                             "is still monitored.")
    else:
        result["message"] = ("Cancelled — note the title is still monitored and "
                             "the release was NOT blocklisted, so it may be "
                             "re-grabbed on the next search.")
    return result


@mcp.tool()
async def get_library_info(title: str, service: str = "radarr") -> dict:
    """Check what you actually HAVE on disk for a title already in the library.
    Reports whether the file exists, its path, size, and quality/resolution —
    the difference between 'monitored in Radarr' and 'you own the 1080p BluRay
    at this path, 23 GB'. Use to answer 'do I already have X', 'what quality is
    my copy of X', or 'is X actually downloaded'. service: 'radarr' (movies) or
    'sonarr' (tv). Read-only."""
    if service.lower().startswith("son"):
        base, key, svc = SONARR_URL, SONARR_API_KEY, "sonarr"
    else:
        base, key, svc = RADARR_URL, RADARR_API_KEY, "radarr"
    if not (base and key):
        return {"error": f"{service} not configured"}

    if svc == "radarr":
        # find the movie in the library by title
        movies = await _arr_get(base, key, "movie")
        match = next((m for m in movies
                      if title.lower() in (m.get("title") or "").lower()), None)
        if not match:
            return {"in_library": False, "title": title,
                    "message": f"'{title}' is not in Radarr's library."}
        info: dict[str, Any] = {
            "in_library": True, "title": match.get("title"),
            "year": match.get("year"), "tmdb_id": match.get("tmdbId"),
            "monitored": match.get("monitored"),
            "has_file": match.get("hasFile", False),
            "size_on_disk": _fmt_bytes(match.get("sizeOnDisk", 0)),
            "path": match.get("path"),
        }
        if match.get("hasFile") and match.get("id"):
            try:
                files = await _arr_get(base, key, "moviefile",
                                       {"movieId": match["id"]})
                f = files[0] if isinstance(files, list) and files else files
                if f:
                    q = (f.get("quality") or {}).get("quality") or {}
                    mi = f.get("mediaInfo") or {}
                    info["file"] = {
                        "relative_path": f.get("relativePath"),
                        "size": _fmt_bytes(f.get("size", 0)),
                        "quality": q.get("name"),
                        "resolution": q.get("resolution") or mi.get("resolution"),
                        "video_codec": mi.get("videoCodec"),
                        "audio": mi.get("audioCodec"),
                    }
            except Exception as e:
                info["file_lookup_error"] = str(e)
        info["message"] = ("Downloaded — file present." if info["has_file"]
                          else "In library but NOT downloaded (no file yet).")
        return info
    else:
        series = await _arr_get(base, key, "series")
        match = next((s for s in series
                      if title.lower() in (s.get("title") or "").lower()), None)
        if not match:
            return {"in_library": False, "title": title,
                    "message": f"'{title}' is not in Sonarr's library."}
        stats = match.get("statistics") or {}
        return {
            "in_library": True, "title": match.get("title"),
            "year": match.get("year"), "tvdb_id": match.get("tvdbId"),
            "monitored": match.get("monitored"),
            "path": match.get("path"),
            "episode_file_count": stats.get("episodeFileCount"),
            "episode_count": stats.get("episodeCount"),
            "total_episodes": stats.get("totalEpisodeCount"),
            "size_on_disk": _fmt_bytes(stats.get("sizeOnDisk", 0)),
            "percent_of_episodes": stats.get("percentOfEpisodes"),
            "message": (f"{stats.get('episodeFileCount', 0)} of "
                        f"{stats.get('totalEpisodeCount', 0)} episodes on disk."),
        }


@mcp.tool()
async def list_missing_episodes(title: str, season: Optional[int] = None,
                                limit: int = 25) -> dict:
    """List missing episodes (no file on disk) of a show already in Sonarr.
    Answers 'which episodes am I missing?' — but BOUNDED so a show missing
    hundreds of episodes never floods the response.

    Behavior:
      * Always returns a per-season summary (missing count per season, and
        whether the WHOLE season is missing) — this is the render-ready overview.
      * Returns a detailed per-episode list (SxxExx + title) only up to `limit`
        items (default 25), sorted by season/episode; if more exist, the summary
        says how many are hidden. Whole-season gaps are collapsed in the summary
        rather than listed episode-by-episode.
      * Pass `season=N` to get the full detailed list for just that season.
    Counts split monitored (Sonarr will grab on search) vs unmonitored (need
    set_season_monitoring first). Read-only. Use instead of reading the
    filesystem."""
    if not (SONARR_URL and SONARR_API_KEY):
        return {"error": "Sonarr not configured"}
    series_all = await _arr_get(SONARR_URL, SONARR_API_KEY, "series")
    match = next((s for s in series_all
                  if title.lower() in (s.get("title") or "").lower()), None)
    if not match:
        return {"error": f"'{title}' is not in Sonarr's library."}

    episodes = await _arr_get(SONARR_URL, SONARR_API_KEY, "episode",
                              {"seriesId": match["id"]})

    # Tally per season: total aired, missing, and monitored-missing.
    from collections import defaultdict
    season_total = defaultdict(int)      # aired episodes that exist
    season_missing_mon = defaultdict(int)
    season_missing_unmon = defaultdict(int)
    detailed = []  # candidate detailed rows (respecting season filter)

    for ep in episodes:
        sn = ep.get("seasonNumber")
        if sn == 0:  # skip specials unless explicitly asked
            if season != 0:
                continue
        if not ep.get("hasAired", True):
            continue  # ignore unaired
        season_total[sn] += 1
        if ep.get("hasFile"):
            continue
        # it's missing
        if ep.get("monitored"):
            season_missing_mon[sn] += 1
        else:
            season_missing_unmon[sn] += 1
        if season is None or sn == season:
            en = ep.get("episodeNumber")
            code = f"S{sn:02d}E{en:02d}" if sn is not None and en is not None else "?"
            detailed.append({
                "episode": code, "season": sn, "ep": en,
                "title": ep.get("title") or "TBA",
                "monitored": bool(ep.get("monitored")),
                "air_date": ep.get("airDate"),
            })

    # Per-season summary, collapsing whole-season gaps.
    season_summary = []
    for sn in sorted(season_total):
        miss = season_missing_mon[sn] + season_missing_unmon[sn]
        if miss == 0:
            continue
        whole = miss == season_total[sn]
        season_summary.append({
            "season": sn,
            "missing": miss,
            "of_total": season_total[sn],
            "monitored_missing": season_missing_mon[sn],
            "unmonitored_missing": season_missing_unmon[sn],
            "whole_season_missing": whole,
            "note": (f"entire season missing ({miss} eps)" if whole
                     else f"{miss} of {season_total[sn]} missing"),
        })

    total_mon = sum(season_missing_mon.values())
    total_unmon = sum(season_missing_unmon.values())
    total_missing = total_mon + total_unmon

    # Detailed list: sort and cap.
    detailed.sort(key=lambda e: (e["season"] or 0, e["ep"] or 0))
    shown = detailed[:max(1, limit)]
    hidden = len(detailed) - len(shown)
    # trim internal sort keys from output rows
    episodes_out = [{"episode": r["episode"], "title": r["title"],
                     "monitored": r["monitored"],
                     **({"air_date": r["air_date"]} if r["air_date"] else {})}
                    for r in shown]

    if season is not None:
        scope = f" season {season}"
    else:
        scope = ""
    if total_missing == 0:
        line = f"{match.get('title')}{scope}: nothing missing — complete."
    elif hidden > 0:
        line = (f"{match.get('title')}{scope}: {total_missing} missing "
                f"({total_mon} monitored / {total_unmon} unmonitored). "
                f"Showing {len(episodes_out)} episodes; {hidden} more not listed "
                f"— see season_summary, or pass season=N / raise limit for detail.")
    else:
        line = (f"{match.get('title')}{scope}: {total_missing} missing "
                f"({total_mon} monitored / {total_unmon} unmonitored).")

    return {
        "title": match.get("title"),
        "season_summary": season_summary,   # render-ready overview, always small
        "episodes": episodes_out,           # bounded detailed list
        "summary": {
            "total_missing": total_missing,
            "monitored_missing": total_mon,
            "unmonitored_missing": total_unmon,
            "shown": len(episodes_out),
            "hidden": hidden,
            "line": line,
        },
        "hint": "For a big backlog, use season_summary (whole-season gaps are "
                "collapsed). To grab monitored ones: search_library(title,"
                "'sonarr'). Unmonitored: set_season_monitoring first, then search.",
    }


@mcp.tool()
async def refresh_jellyfin(library: Optional[str] = None) -> dict:
    """Trigger a Jellyfin library scan so new media appears. Call after a
    download completes. Scans all libraries."""
    if not (JELLYFIN_URL and JELLYFIN_API_KEY):
        return {"error": "Jellyfin not configured"}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as c:
        r = await c.post(f"{JELLYFIN_URL}/Library/Refresh",
                         headers={"X-Emby-Token": JELLYFIN_API_KEY})
        if r.status_code in (200, 204):
            return {"status": "refresh_triggered",
                    "message": "Jellyfin library scan started."}
        return {"error": f"Jellyfin returned {r.status_code}"}


if __name__ == "__main__":
    host = _env("MCP_HOST", "0.0.0.0")
    port = int(_env("MCP_PORT", "8770"))
    mcp.run(transport="http", host=host, port=port)
