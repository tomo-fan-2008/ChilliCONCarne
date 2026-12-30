#!/usr/bin/env python3
"""
MusicBrainz client and normalization helpers for ChilliCONCarne.
"""

import json
import random
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path

APP_NAME = "ChilliCONCarne"
APP_VERSION = "2.5"

MB_BASE = "https://musicbrainz.org/ws/2"
MB_USER_AGENT = (
    f"{APP_NAME}/{APP_VERSION} "
    "(https://github.com/mtolly/onyx; Rock Band CON metadata tool)"
)
MB_MIN_INTERVAL = 1.35  # gentle pacing to reduce 503s
MB_TITLE_FUZZY_THRESHOLD = 0.82
MB_MAX_RETRIES = 7
MB_CACHE_DIR = Path.home() / ".chilliconcarne"
MB_CACHE_FILE = MB_CACHE_DIR / "mb_album_cache.json"

# ── MusicBrainz helpers ────────────────────────────────────────────────────

def _normalize_text(s: str) -> str:
    """Case-fold, Unicode-normalize, strip punctuation/noise, collapse space."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = s.casefold()
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _album_cache_key(artist: str, album: str) -> str:
    return f"{_normalize_text(artist)}|{_normalize_text(album)}"


def _title_similarity(a: str, b: str) -> float:
    na, nb = _normalize_text(a), _normalize_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _artists_match(a: str, b: str) -> bool:
    """Strict after normalization (no fuzzy artist matching)."""
    return _normalize_text(a) == _normalize_text(b) and bool(_normalize_text(a))


def _albums_match(a: str, b: str) -> bool:
    """Strict after normalization (no fuzzy album matching)."""
    return _normalize_text(a) == _normalize_text(b) and bool(_normalize_text(a))


def _parse_track_number(tr: dict) -> int | None:
    """Extract a positive integer track position from a MB track object."""
    num_raw = tr.get("number")
    position = tr.get("position")
    track_number = None
    if num_raw is not None:
        m = re.match(r"^\s*(\d+)", str(num_raw))
        if m:
            track_number = int(m.group(1))
    if track_number is None and position is not None:
        try:
            track_number = int(position)
        except (TypeError, ValueError):
            pass
    if track_number is None or track_number < 1:
        return None
    return track_number


def _artist_credit_name(ac_list) -> str:
    if not ac_list:
        return ""
    parts = []
    for ac in ac_list:
        name = ac.get("name") or (ac.get("artist") or {}).get("name") or ""
        if name:
            parts.append(name)
        joinphrase = ac.get("joinphrase") or ""
        if joinphrase:
            parts.append(joinphrase)
    return "".join(parts).strip() or (
        (ac_list[0].get("name") or (ac_list[0].get("artist") or {}).get("name") or "")
    )


class MusicBrainzClient:
    """
    MusicBrainz client with:
    - Serialized HTTP requests + gentle pacing + jittered backoff on 503/429
    - Persistent album-level JSON cache (~/.chilliconcarne/mb_album_cache.json)
    - Session memory of genuine no-match albums (transient 503s are NOT poisoned)
    - Fallback search query when strict Lucene search returns empty
    - Local title matching against cached tracklists
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._http_lock = threading.Lock()
        self._last_request = 0.0
        self._url_cache = {}
        self._failed_albums = set()
        self._album_cache = self._load_album_cache()

    def _load_album_cache(self) -> dict:
        try:
            if MB_CACHE_FILE.is_file():
                with MB_CACHE_FILE.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and "albums" in data:
                    return data
        except Exception:
            pass
        return {"version": 1, "albums": {}}

    def _save_album_cache(self):
        try:
            MB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = MB_CACHE_FILE.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(self._album_cache, f, ensure_ascii=False, indent=2)
            tmp.replace(MB_CACHE_FILE)
        except Exception:
            pass

    def clear_album_cache(self, artist: str | None = None, album: str | None = None):
        with self._lock:
            if artist and album:
                key = _album_cache_key(artist, album)
                self._album_cache.get("albums", {}).pop(key, None)
                self._failed_albums.discard(key)
            else:
                self._album_cache = {"version": 1, "albums": {}}
                self._failed_albums.clear()
            self._save_album_cache()

    def _throttle(self):
        now = time.monotonic()
        wait = MB_MIN_INTERVAL - (now - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _get_json(self, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        params.setdefault("fmt", "json")
        query = urllib.parse.urlencode(params, doseq=True)
        url = f"{MB_BASE}{path}?{query}" if query else f"{MB_BASE}{path}"

        with self._lock:
            if url in self._url_cache:
                return self._url_cache[url]

        with self._http_lock:
            with self._lock:
                if url in self._url_cache:
                    return self._url_cache[url]

            last_error = None
            for attempt in range(MB_MAX_RETRIES):
                self._throttle()
                req = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": MB_USER_AGENT,
                        "Accept": "application/json",
                    },
                    method="GET",
                )
                try:
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    with self._lock:
                        self._url_cache[url] = data
                    return data
                except urllib.error.HTTPError as e:
                    last_error = e
                    if e.code in (503, 429, 502, 504):
                        ra = e.headers.get("Retry-After")
                        if ra and str(ra).isdigit():
                            delay = max(int(ra), 1)
                        else:
                            delay = min(2.0 * (1.7 ** attempt), 25.0) + random.uniform(0.25, 1.25)
                        time.sleep(delay)
                        continue
                    raise
                except (urllib.error.URLError, TimeoutError, OSError) as e:
                    last_error = e
                    delay = min(2.0 ** attempt, 12.0) + random.uniform(0.2, 0.8)
                    time.sleep(delay)
                    continue
            raise RuntimeError(
                f"MusicBrainz request failed after {MB_MAX_RETRIES} attempts: {last_error}"
            )

    def search_releases(self, artist: str, album: str, limit: int = 15) -> list:
        q_artist = artist.replace('"', " ").strip()
        q_album = album.replace('"', " ").strip()
        query = f'artist:"{q_artist}" AND release:"{q_album}"'
        data = self._get_json("/release", {"query": query, "limit": str(limit)})
        releases = data.get("releases") or []
        if releases:
            return releases

        fallback_query = f"{q_artist} {q_album}".strip()
        if fallback_query:
            fallback_data = self._get_json(
                "/release", {"query": fallback_query, "limit": str(limit)}
            )
            return fallback_data.get("releases") or []
        return []

    def get_release_with_tracks(self, release_mbid: str) -> dict:
        return self._get_json(
            f"/release/{release_mbid}",
            {"inc": "recordings+artist-credits"},
        )

    def _extract_tracklist(self, full_release: dict, fallback_artist: str, fallback_album: str) -> dict:
        rel_title = full_release.get("title") or fallback_album
        rel_artist = _artist_credit_name(full_release.get("artist-credit") or []) or fallback_artist
        mbid = full_release.get("id") or ""

        tracks = []
        absolute = 0
        for medium in full_release.get("media") or []:
            for tr in medium.get("tracks") or medium.get("track") or []:
                absolute += 1
                tr_title = tr.get("title") or ""
                num = _parse_track_number(tr)
                if num is None:
                    num = absolute
                tracks.append(
                    {
                        "title": tr_title,
                        "track_number": num,
                        "absolute": absolute,
                    }
                )

        return {
            "artist": rel_artist,
            "album": rel_title,
            "release_mbid": mbid,
            "status": full_release.get("status") or "",
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tracks": tracks,
        }

    def _pick_best_release(self, releases: list, artist: str, album: str) -> dict | None:
        ranked = []
        for rel in releases:
            rel_title = rel.get("title") or ""
            rel_artist = _artist_credit_name(rel.get("artist-credit") or [])
            if not _artists_match(artist, rel_artist) or not _albums_match(album, rel_title):
                continue
            if not rel.get("id"):
                continue
            status = (rel.get("status") or "").lower()
            score = float(rel.get("score") or 0)
            official_bonus = 1000 if status == "official" else 0
            ranked.append((official_bonus + score, rel))
        if not ranked:
            return None
        ranked.sort(key=lambda x: -x[0])
        return ranked[0][1]

    def ensure_album(self, artist: str, album: str, force_refresh: bool = False) -> dict | None:
        if not (artist and album):
            return None

        key = _album_cache_key(artist, album)

        if not force_refresh:
            with self._lock:
                cached = self._album_cache.get("albums", {}).get(key)
                if cached and cached.get("tracks"):
                    return cached
                if key in self._failed_albums:
                    return None

        try:
            releases = self.search_releases(artist, album)
            best = self._pick_best_release(releases, artist, album)
            if not best:
                with self._lock:
                    self._failed_albums.add(key)
                return None

            full = self.get_release_with_tracks(best["id"])
            full_artist = _artist_credit_name(full.get("artist-credit") or []) or artist
            full_album = full.get("title") or album
            if not _artists_match(artist, full_artist) or not _albums_match(album, full_album):
                with self._lock:
                    self._failed_albums.add(key)
                return None

            record = self._extract_tracklist(full, artist, album)
            if not record["tracks"]:
                with self._lock:
                    self._failed_albums.add(key)
                return None

            with self._lock:
                self._album_cache.setdefault("albums", {})[key] = record
                self._failed_albums.discard(key)
                self._save_album_cache()
            return record

        except Exception:
            raise

    def match_title_on_album(self, album_record: dict, title: str) -> list[dict]:
        if not album_record or not title:
            return []

        artist = album_record.get("artist") or ""
        album = album_record.get("album") or ""
        mbid = album_record.get("release_mbid") or ""

        exact = []
        fuzzy = []
        for tr in album_record.get("tracks") or []:
            tr_title = tr.get("title") or ""
            num = tr.get("track_number")
            if not num or num < 1:
                continue
            sim = _title_similarity(title, tr_title)
            entry = {
                "track_number": int(num),
                "artist": artist,
                "title": tr_title,
                "album": album,
                "release_mbid": mbid,
                "score_hint": sim,
            }
            if sim >= 1.0:
                exact.append(entry)
            elif sim >= MB_TITLE_FUZZY_THRESHOLD:
                fuzzy.append(entry)

        pool = exact if exact else fuzzy
        seen = set()
        unique = []
        for c in sorted(pool, key=lambda x: (-x["score_hint"], x["track_number"])):
            k = (c["track_number"], _normalize_text(c["title"]))
            if k in seen:
                continue
            seen.add(k)
            unique.append(c)
        return unique

    def find_track_numbers(
        self, artist: str, title: str, album: str, force_refresh: bool = False
    ) -> list[dict]:
        if not (artist and title and album):
            return []
        record = self.ensure_album(artist, album, force_refresh=force_refresh)
        if not record:
            return []
        return self.match_title_on_album(record, title)


_mb_client = MusicBrainzClient()
