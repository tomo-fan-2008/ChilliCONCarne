#!/usr/bin/env python3
"""
ChilliCONCarne – modern UI for bulk-editing Rock Band CON metadata via Onyx.
Optional MusicBrainz integration for automatic album track-number lookup.
Optional tkinterdnd2 support for dragging specific CON files without scanning a folder.
Optional Pillow support for displaying and replacing album art previews.
"""

import os
import sys
import shutil
import subprocess
import threading
import queue
import time
import json
import re
import random
import hashlib
import unicodedata
import urllib.request
import urllib.parse
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from difflib import SequenceMatcher
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import yaml

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    Image = None
    ImageTk = None
    HAS_PIL = False


APP_NAME = "ChilliCONCarne"
APP_VERSION = "2.5"
EXTENSIONS = (".rb3con", "_rb3con", ".con")
ART_EXTENSIONS = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".png_xbox", ".dds")
ALBUMART_SCRIPT = Path(__file__).resolve().parent / "albumart.py"
IMPORT_TIMEOUT = 10
IMPORT_INTERVAL = 0.25

# Concurrency limits (kept conservative so Onyx/disk/MusicBrainz stay happy)
MAX_IMPORT_WORKERS = min(4, max(2, (os.cpu_count() or 2)))
MAX_BUILD_WORKERS = min(3, max(1, (os.cpu_count() or 2) // 2))

# MusicBrainz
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

# ── Colour palette (dark modern) ───────────────────────────────────────────
COLORS = {
    "bg":           "#0f1115",
    "surface":      "#1a1d24",
    "surface2":     "#242831",
    "border":       "#2e3340",
    "accent":       "#e85d04",          # chilli orange
    "accent_hover": "#f48c06",
    "accent_dim":   "#c2410c",
    "text":         "#e8eaed",
    "text_dim":     "#9aa0a6",
    "text_muted":   "#6b7280",
    "success":      "#22c55e",
    "error":        "#ef4444",
    "warning":      "#eab308",
    "row_alt":      "#161920",
    "select":       "#3b2a1a",
    "select_fg":    "#ffb347",
}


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


class ToolTip:
    def __init__(self, widget, text, delay=450):
        self.widget = widget
        self.text = text
        self.delay = delay
        self._id = None
        self._tip = None
        widget.bind("<Enter>", self._schedule)
        widget.bind("<Leave>", self._hide)
        widget.bind("<ButtonPress>", self._hide)

    def _schedule(self, _=None):
        self._hide()
        self._id = self.widget.after(self.delay, self._show)

    def _show(self):
        if self._tip or not self.text:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self._tip = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        tw.configure(bg=COLORS["border"])
        lbl = tk.Label(
            tw,
            text=self.text,
            justify="left",
            background=COLORS["surface2"],
            foreground=COLORS["text"],
            relief="flat",
            borderwidth=0,
            font=("Segoe UI", 9),
            padx=10,
            pady=6,
        )
        lbl.pack(padx=1, pady=1)

    def _hide(self, _=None):
        if self._id:
            self.widget.after_cancel(self._id)
            self._id = None
        if self._tip:
            self._tip.destroy()
            self._tip = None


def _import_stem_and_dir(original: Path) -> tuple[str, Path]:
    import_stem = original.name
    for suffix in (".rb3con", "_rb3con", ".con"):
        if import_stem.lower().endswith(suffix):
            import_stem = import_stem[: -len(suffix)]
            break
    return import_stem, original.parent / f"{import_stem}_import"


def _is_con_file(path: Path) -> bool:
    return path.is_file() and path.name.lower().endswith(EXTENSIONS)


def _is_art_file(path: Path) -> bool:
    return path.is_file() and path.name.lower().endswith(ART_EXTENSIONS)


EDITABLE_FIELDS = ("artist", "track", "album", "track_number", "genre", "author", "year")


def _metadata_snapshot(song: dict) -> dict[str, str]:
    return {k: str(song.get(k, "") or "") for k in EDITABLE_FIELDS}


def _is_song_dirty(song: dict) -> bool:
    if song.get("custom_art"):
        return True
    baseline = song.get("baseline")
    if not isinstance(baseline, dict):
        return True
    return _metadata_snapshot(song) != baseline


def _run_albumart(command: str, input_path: Path, output_path: Path) -> None:
    """Invoke albumart.py via subprocess to encode or decode .png_xbox images."""
    if not ALBUMART_SCRIPT.is_file():
        raise FileNotFoundError(f"albumart.py not found at {ALBUMART_SCRIPT}")
    result = subprocess.run(
        [sys.executable, str(ALBUMART_SCRIPT), command, str(input_path), str(output_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"albumart.py {command} failed: {result.stderr or result.stdout or 'Unknown error'}"
        )


def _resolve_art_path(yaml_path: Path, art_name: str | None) -> Path | None:
    if not art_name:
        return None
    p = Path(art_name)
    if p.is_absolute() and p.is_file():
        return p
    candidate = yaml_path.parent / art_name
    if candidate.is_file():
        return candidate
    # Check for .png_xbox alongside the configured name
    for fallback in (
        "cover.png_xbox",
        "gen/cover.png_xbox",
        "cover.png",
        "cover.jpg",
        "art.png",
        "art.jpg",
    ):
        c = yaml_path.parent / fallback
        if c.is_file():
            return c
    return None


class App:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME}  ·  {APP_VERSION}")
        self.root.geometry("1340x760")
        self.root.minsize(980, 560)
        self.root.configure(bg=COLORS["bg"])

        try:
            self.root.iconbitmap(default="")
        except Exception:
            pass

        self.folder = None
        self.songs = []
        self.import_dirs = set()
        self.events = queue.Queue()
        self.busy = False
        self._quitting = False
        self._filter = ""
        self._art_photo = None
        self._selected_song = None

        self._setup_styles()
        self.build_ui()
        self._setup_dnd()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll_events)

        self.root.bind("<Control-o>", lambda e: self.choose_folder())
        self.root.bind("<Control-O>", lambda e: self.choose_folder())
        self.root.bind("<Control-s>", lambda e: self.save_all())
        self.root.bind("<Control-S>", lambda e: self.save_all())
        self.root.bind("<Control-f>", lambda e: self.search_entry.focus_set())
        self.root.bind("<Control-F>", lambda e: self.search_entry.focus_set())
        self.root.bind("<F5>", lambda e: self.clear_list(force_cleanup=True))

    # ── Styles ─────────────────────────────────────────────────────────────
    def _setup_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=COLORS["bg"], foreground=COLORS["text"])
        style.configure("TFrame", background=COLORS["bg"])
        style.configure("Surface.TFrame", background=COLORS["surface"])
        style.configure("Surface2.TFrame", background=COLORS["surface2"])

        style.configure("TLabel", background=COLORS["bg"], foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("Title.TLabel", background=COLORS["bg"], foreground=COLORS["text"], font=("Segoe UI", 22, "bold"))
        style.configure("Subtitle.TLabel", background=COLORS["bg"], foreground=COLORS["text_dim"], font=("Segoe UI", 9))
        style.configure("Status.TLabel", background=COLORS["surface"], foreground=COLORS["text_dim"], font=("Segoe UI", 9))
        style.configure("Accent.TLabel", background=COLORS["bg"], foreground=COLORS["accent"], font=("Segoe UI", 11, "bold"))

        style.configure(
            "TButton",
            background=COLORS["surface2"],
            foreground=COLORS["text"],
            borderwidth=0,
            focuscolor=COLORS["accent"],
            font=("Segoe UI", 10),
            padding=(14, 8),
        )
        style.map(
            "TButton",
            background=[("active", COLORS["border"]), ("disabled", COLORS["surface"])],
            foreground=[("disabled", COLORS["text_muted"])],
        )

        style.configure(
            "Accent.TButton",
            background=COLORS["accent"],
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(18, 9),
        )
        style.map(
            "Accent.TButton",
            background=[("active", COLORS["accent_hover"]), ("disabled", COLORS["accent_dim"])],
            foreground=[("disabled", "#ffffffaa")],
        )

        style.configure(
            "Ghost.TButton",
            background=COLORS["bg"],
            foreground=COLORS["text_dim"],
            font=("Segoe UI", 9),
            padding=(10, 6),
        )
        style.map(
            "Ghost.TButton",
            background=[("active", COLORS["surface2"])],
            foreground=[("active", COLORS["text"])],
        )

        style.configure(
            "Treeview",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            fieldbackground=COLORS["surface"],
            borderwidth=0,
            rowheight=32,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Treeview.Heading",
            background=COLORS["surface2"],
            foreground=COLORS["text_dim"],
            borderwidth=0,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padding=(8, 10),
        )
        style.map(
            "Treeview",
            background=[("selected", COLORS["select"])],
            foreground=[("selected", COLORS["select_fg"])],
        )
        style.map(
            "Treeview.Heading",
            background=[("active", COLORS["border"])],
            foreground=[("active", COLORS["text"])],
        )

        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=COLORS["surface2"],
            background=COLORS["accent"],
            borderwidth=0,
            thickness=6,
            lightcolor=COLORS["accent"],
            darkcolor=COLORS["accent"],
        )

        style.configure(
            "TEntry",
            fieldbackground=COLORS["surface2"],
            foreground=COLORS["text"],
            insertcolor=COLORS["text"],
            borderwidth=0,
            padding=8,
            font=("Segoe UI", 10),
        )

        style.configure(
            "Vertical.TScrollbar",
            background=COLORS["surface2"],
            troughcolor=COLORS["surface"],
            borderwidth=0,
            arrowsize=12,
            width=12,
        )
        style.map("Vertical.TScrollbar", background=[("active", COLORS["border"])])

    # ── UI construction ────────────────────────────────────────────────────
    def build_ui(self):
        header = ttk.Frame(self.root, style="TFrame", padding=(20, 16, 20, 8))
        header.pack(fill="x")

        left_header = ttk.Frame(header)
        left_header.pack(side="left", fill="y")

        title_row = ttk.Frame(left_header)
        title_row.pack(anchor="w")

        tk.Label(
            title_row,
            text="🌶️",
            font=("Segoe UI Emoji", 26),
            bg=COLORS["bg"],
            fg=COLORS["accent"],
        ).pack(side="left", padx=(0, 10))

        ttk.Label(title_row, text=APP_NAME, style="Title.TLabel").pack(side="left")
        ttk.Label(
            left_header,
            text="Edit metadata & album art → rebuild CON files with Onyx",
            style="Subtitle.TLabel",
        ).pack(anchor="w", padx=(42, 0), pady=(2, 0))

        right_header = ttk.Frame(header)
        right_header.pack(side="right")

        self.add_files_btn = ttk.Button(
            right_header,
            text="  ➕  Add files",
            command=self.add_files,
            style="TButton",
        )
        self.add_files_btn.pack(side="left", padx=(0, 8))
        ToolTip(self.add_files_btn, "Select specific .rb3con / .con files without scanning a folder")

        self.folder_btn = ttk.Button(
            right_header,
            text="  📁  Choose folder",
            command=self.choose_folder,
            style="TButton",
        )
        self.folder_btn.pack(side="left", padx=(0, 8))
        ToolTip(self.folder_btn, "Open a folder containing .rb3con / .con files\n(Ctrl+O)")

        path_bar = ttk.Frame(self.root, style="Surface.TFrame", padding=(20, 10))
        path_bar.pack(fill="x", padx=16, pady=(4, 0))

        tk.Label(
            path_bar,
            text="📂",
            font=("Segoe UI Emoji", 12),
            bg=COLORS["surface"],
            fg=COLORS["text_dim"],
        ).pack(side="left", padx=(0, 8))

        self.folder_label = tk.Label(
            path_bar,
            text="No folder or files loaded — drag CON files here, click “Add files”, or “Choose folder”",
            font=("Segoe UI", 10),
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            anchor="w",
        )
        self.folder_label.pack(side="left", fill="x", expand=True)

        self.count_label = tk.Label(
            path_bar,
            text="",
            font=("Segoe UI", 9, "bold"),
            bg=COLORS["surface"],
            fg=COLORS["accent"],
        )
        self.count_label.pack(side="right")

        toolbar = ttk.Frame(self.root, padding=(20, 12, 20, 4))
        toolbar.pack(fill="x")

        ttk.Label(
            toolbar,
            text="Double-click any cell to edit  ·  Select a song to inspect/replace album art",
            style="Subtitle.TLabel",
        ).pack(side="left")

        search_frame = ttk.Frame(toolbar)
        search_frame.pack(side="right")

        self.mb_one_btn = ttk.Button(
            search_frame,
            text="  🎵  MB lookup",
            command=self.mb_lookup_selected,
            style="TButton",
        )
        self.mb_one_btn.pack(side="left", padx=(0, 6))
        ToolTip(self.mb_one_btn, "Look up track number on MusicBrainz for the selected song")

        self.mb_all_btn = ttk.Button(
            search_frame,
            text="  Autofill track #s",
            command=self.mb_lookup_all,
            style="TButton",
        )
        self.mb_all_btn.pack(side="left", padx=(0, 6))
        ToolTip(self.mb_all_btn, "One MusicBrainz lookup per album, then match all tracks locally")

        self.mb_refresh_btn = ttk.Button(
            search_frame,
            text="  ↻ Refresh MB cache",
            command=self.mb_refresh_cache,
            style="Ghost.TButton",
        )
        self.mb_refresh_btn.pack(side="left", padx=(0, 12))
        ToolTip(self.mb_refresh_btn, f"Clear the local MusicBrainz album cache\n({MB_CACHE_FILE})")

        tk.Label(
            search_frame,
            text="🔍",
            font=("Segoe UI Emoji", 11),
            bg=COLORS["bg"],
            fg=COLORS["text_dim"],
        ).pack(side="left", padx=(0, 6))

        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", self._on_search)
        self.search_entry = ttk.Entry(search_frame, textvariable=self.search_var, width=26)
        self.search_entry.pack(side="left")
        ToolTip(self.search_entry, "Filter by artist, track, album, genre, author, year or filename\n(Ctrl+F)")

        clear_btn = ttk.Button(
            search_frame,
            text="✕",
            width=3,
            command=self._clear_search,
            style="Ghost.TButton",
        )
        clear_btn.pack(side="left", padx=(4, 0))
        ToolTip(clear_btn, "Clear filter")

        # Main split: table on left, album art inspector on right
        main_pane = ttk.Frame(self.root, style="TFrame")
        main_pane.pack(fill="both", expand=True, padx=16, pady=(8, 0))

        table_frame = ttk.Frame(main_pane, style="Surface.TFrame")
        table_frame.pack(side="left", fill="both", expand=True)

        columns = ("filename", "artist", "track", "album", "track_number", "genre", "author", "year")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")

        headings = {
            "filename": "Original file",
            "artist": "Artist",
            "track": "Track",
            "album": "Album",
            "track_number": "#",
            "genre": "Genre",
            "author": "Author",
            "year": "Year",
        }
        widths = {
            "filename": 210,
            "artist": 170,
            "track": 170,
            "album": 200,
            "track_number": 55,
            "genre": 120,
            "author": 120,
            "year": 75,
        }
        anchors = {
            "filename": "w",
            "artist": "w",
            "track": "w",
            "album": "w",
            "track_number": "center",
            "genre": "w",
            "author": "w",
            "year": "center",
        }

        for col in columns:
            self.table.heading(col, text=headings[col], anchor="w")
            self.table.column(
                col,
                width=widths[col],
                minwidth=55,
                anchor=anchors[col],
                stretch=(col not in ("track_number", "year")),
            )

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview, style="Vertical.TScrollbar")
        self.table.configure(yscrollcommand=vsb.set)
        self.table.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.table.bind("<<TreeviewSelect>>", self._on_select_song)
        self.table.bind("<Double-1>", self.edit_cell)
        self.table.tag_configure("odd", background=COLORS["row_alt"])
        self.table.tag_configure("even", background=COLORS["surface"])

        # Album art panel
        art_panel = ttk.Frame(main_pane, style="Surface.TFrame", padding=14)
        art_panel.pack(side="right", fill="y", padx=(12, 0))
        art_panel.configure(width=250)

        ttk.Label(
            art_panel,
            text="Album Art",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w")

        self.art_canvas = tk.Label(
            art_panel,
            text="No song selected",
            width=28,
            height=13,
            bg=COLORS["surface2"],
            fg=COLORS["text_muted"],
            font=("Segoe UI", 9),
            relief="flat",
        )
        self.art_canvas.pack(pady=(10, 8))

        self.art_meta_label = tk.Label(
            art_panel,
            text="",
            bg=COLORS["surface"],
            fg=COLORS["text_dim"],
            font=("Segoe UI", 8),
            wraplength=220,
            justify="center",
        )
        self.art_meta_label.pack(pady=(0, 8))

        self.replace_art_btn = ttk.Button(
            art_panel,
            text="🖼  Replace album art",
            command=self.replace_album_art,
            style="TButton",
            state="disabled",
        )
        self.replace_art_btn.pack(fill="x", pady=(0, 6))
        ToolTip(self.replace_art_btn, "Choose a PNG/JPG/BMP/WEBP image to replace the selected song's album art")

        self.reset_art_btn = ttk.Button(
            art_panel,
            text="↺  Revert art",
            command=self.revert_album_art,
            style="Ghost.TButton",
            state="disabled",
        )
        self.reset_art_btn.pack(fill="x")

        prog_frame = ttk.Frame(self.root, padding=(16, 8, 16, 0))
        prog_frame.pack(fill="x")
        self.progress = ttk.Progressbar(prog_frame, mode="determinate", style="Horizontal.TProgressbar")
        self.progress.pack(fill="x")

        log_header = ttk.Frame(self.root, padding=(20, 10, 20, 2))
        log_header.pack(fill="x")
        ttk.Label(log_header, text="Activity log", style="Subtitle.TLabel").pack(side="left")
        ttk.Button(log_header, text="Clear", command=self._clear_log, style="Ghost.TButton").pack(side="right")

        log_frame = ttk.Frame(self.root, style="Surface.TFrame")
        log_frame.pack(fill="x", padx=16, pady=(0, 0))

        self.log = tk.Text(
            log_frame,
            height=6,
            wrap="word",
            bg=COLORS["surface"],
            fg=COLORS["text_dim"],
            insertbackground=COLORS["text"],
            selectbackground=COLORS["select"],
            selectforeground=COLORS["select_fg"],
            font=("Cascadia Code", 9) if self._font_exists("Cascadia Code") else ("Consolas", 9),
            relief="flat",
            borderwidth=0,
            padx=12,
            pady=8,
            state="disabled",
        )
        self.log.pack(fill="x")
        self.log.tag_configure("ok", foreground=COLORS["success"])
        self.log.tag_configure("fail", foreground=COLORS["error"])
        self.log.tag_configure("info", foreground=COLORS["text_dim"])
        self.log.tag_configure("warn", foreground=COLORS["warning"])

        bottom = ttk.Frame(self.root, style="Surface.TFrame", padding=(16, 12))
        bottom.pack(fill="x", side="bottom")

        self.status = tk.Label(
            bottom,
            text="Ready",
            font=("Segoe UI", 9),
            bg=COLORS["surface"],
            fg=COLORS["text_dim"],
            anchor="w",
        )
        self.status.pack(side="left", fill="x", expand=True)

        self.save_button = ttk.Button(
            bottom,
            text="  🔥  Save & Overwrite",
            command=self.save_all,
            style="Accent.TButton",
            state="disabled",
        )
        self.save_button.pack(side="right")
        ToolTip(
            self.save_button,
            "Write edited metadata & album art, rebuild every CON file in parallel\n"
            "Cleans up *_import folders after saving\n(Ctrl+S)",
        )

    def _setup_dnd(self):
        if not HAS_DND:
            self.log_message(
                "ℹ  Drag-and-drop disabled (install tkinterdnd2 to drag CON files directly; use “Add files”)",
                "info",
            )
            return
        for widget in (self.root, self.table):
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop_files)
            except Exception:
                pass
        try:
            self.art_canvas.drop_target_register(DND_FILES)
            self.art_canvas.dnd_bind("<<Drop>>", self._on_drop_art)
        except Exception:
            pass

    # ── Helpers ────────────────────────────────────────────────────────────
    @staticmethod
    def _font_exists(name):
        try:
            import tkinter.font as tkfont
            return name in tkfont.families()
        except Exception:
            return False

    def log_message(self, message, tag="info"):
        self.log.configure(state="normal")
        self.log.insert("end", message + "\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _clear_search(self):
        self.search_var.set("")

    def clear_list(self, force_cleanup: bool = False):
        if self.busy or (not self.songs and not self.import_dirs and not force_cleanup):
            return
        if self.songs and any(_is_song_dirty(s) for s in self.songs):
            if not messagebox.askyesno(
                APP_NAME,
                "Some songs have unsaved changes.\n\nClear the list anyway?",
            ):
                return

        removed, errors = self.cleanup_import_dirs(log_result=False)

        self.songs.clear()
        self.import_dirs.clear()
        self.folder = None
        self._selected_song = None
        self._render_art_preview(None)
        self.table.delete(*self.table.get_children())
        self.search_var.set("")
        self.count_label.config(text="")
        self.folder_label.config(
            text="No folder or files loaded — drag CON files here, click “Add files”, or “Choose folder”",
            fg=COLORS["text_muted"],
        )
        self.save_button.config(state="disabled")
        self.progress["value"] = 0
        self.status.config(text="List cleared")
        self.log_message("🧹  Cleared song list (F5)", "info")
        if removed:
            self.log_message(f"🧹  Cleaned up {removed} _import folder(s)", "ok")
        for err in errors:
            self.log_message(f"⚠  Cleanup failed for {err}", "warn")

    def _on_search(self, *_):
        self._filter = self.search_var.get().strip().lower()
        self._refresh_table()

    def _song_values(self, song: dict) -> tuple:
        dirty = _is_song_dirty(song)
        prefix = "* " if dirty else ""
        return (
            f"{prefix}{song['original'].name}",
            song["artist"],
            song["track"],
            song["album"],
            song["track_number"],
            song["genre"],
            song["author"],
            song["year"],
        )

    def _refresh_table(self):
        self.table.delete(*self.table.get_children())
        visible = 0
        for song in self.songs:
            if self._filter:
                haystack = " ".join(str(v) for v in self._song_values(song)).lower()
                if self._filter not in haystack:
                    song["item"] = None
                    continue

            tag = "even" if visible % 2 == 0 else "odd"
            item = self.table.insert("", "end", values=self._song_values(song), tags=(tag,))
            song["item"] = item
            visible += 1

        total = len(self.songs)
        if self._filter:
            self.count_label.config(text=f"{visible} / {total} shown")
        else:
            self.count_label.config(text=f"{total} song{'s' if total != 1 else ''}" if total else "")

    def _set_busy(self, busy: bool, status: str | None = None):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.add_files_btn.config(state=state)
        self.folder_btn.config(state=state)
        self.mb_one_btn.config(state=state)
        self.mb_all_btn.config(state=state)
        self.mb_refresh_btn.config(state=state)
        if not busy and self.songs:
            self.save_button.config(state="normal")
        else:
            self.save_button.config(state="disabled")
        if not busy and self._selected_song is not None:
            self.replace_art_btn.config(state="normal")
            self.reset_art_btn.config(
                state="normal" if self._selected_song.get("custom_art") else "disabled"
            )
        else:
            self.replace_art_btn.config(state="disabled")
            self.reset_art_btn.config(state="disabled")
        if status is not None:
            self.status.config(text=status)

    def _apply_track_number(self, song, number: int):
        value = str(number)
        song["track_number"] = value
        item = song.get("item")
        if item and self.table.exists(item):
            self.table.item(item, values=self._song_values(song))

    # ── Album art preview & replacement ────────────────────────────────────
    def _on_select_song(self, _event=None):
        sel = self.table.selection()
        if not sel:
            self._selected_song = None
            self._render_art_preview(None)
            return
        item = sel[0]
        song = next((s for s in self.songs if s.get("item") == item), None)
        self._selected_song = song
        self._render_art_preview(song)

    def _render_art_preview(self, song: dict | None):
        self._art_photo = None
        if not song:
            self.art_canvas.config(image="", text="No song selected", width=28, height=13)
            self.art_meta_label.config(text="")
            self.replace_art_btn.config(state="disabled")
            self.reset_art_btn.config(state="disabled")
            return

        self.replace_art_btn.config(state="normal" if not self.busy else "disabled")
        has_custom = bool(song.get("custom_art"))
        self.reset_art_btn.config(state="normal" if (has_custom and not self.busy) else "disabled")

        art_path = song.get("custom_art") or song.get("art_path")
        if not art_path or not Path(art_path).is_file():
            self.art_canvas.config(image="", text="No album art found", width=28, height=13)
            self.art_meta_label.config(text=song.get("art_file") or "")
            return

        art_path = Path(art_path)
        preview_path = art_path
        temp_preview = None
        if art_path.suffix.lower() == ".png_xbox":
            temp_preview = art_path.with_name(f".{art_path.stem}_preview.png")
            try:
                _run_albumart("decode", art_path, temp_preview)
                preview_path = temp_preview
            except Exception as exc:
                self.art_canvas.config(image="", text=f"Decode error:\n{exc}", width=28, height=13)
                self.art_meta_label.config(text=art_path.name)
                return

        try:
            if HAS_PIL:
                try:
                    with Image.open(preview_path) as im:
                        orig_size = im.size
                        thumb = im.convert("RGBA").resize((220, 220), Image.Resampling.LANCZOS)
                        if ImageTk is not None:
                            self._art_photo = ImageTk.PhotoImage(thumb)
                        else:
                            tmp_thumb = preview_path.with_name(f".{preview_path.stem}_thumb.png")
                            try:
                                thumb.save(tmp_thumb, format="PNG")
                                self._art_photo = tk.PhotoImage(file=str(tmp_thumb))
                            finally:
                                with suppress(OSError):
                                    tmp_thumb.unlink()
                    self.art_canvas.config(image=self._art_photo, text="", width=220, height=220)
                    tag = " (pending replacement)" if has_custom else ""
                    self.art_meta_label.config(
                        text=f"{art_path.name} · {orig_size[0]}×{orig_size[1]}{tag}"
                    )
                    return
                except Exception as exc:
                    self.art_canvas.config(image="", text=f"Preview error:\n{exc}", width=28, height=13)
                    self.art_meta_label.config(text=art_path.name)
                    return

            if preview_path.suffix.lower() == ".png":
                try:
                    raw = tk.PhotoImage(file=str(preview_path))
                    scale = max(1, raw.width() // 220)
                    self._art_photo = raw.subsample(scale, scale) if scale > 1 else raw
                    self.art_canvas.config(image=self._art_photo, text="", width=220, height=220)
                    tag = " (pending replacement)" if has_custom else ""
                    self.art_meta_label.config(text=f"{art_path.name}{tag}")
                    return
                except Exception:
                    pass
        finally:
            if temp_preview and temp_preview.exists():
                with suppress(OSError):
                    temp_preview.unlink()

        self.art_canvas.config(
            image="",
            text="Install Pillow for preview\n(replacement still works)",
            width=28,
            height=13,
        )
        self.art_meta_label.config(text=art_path.name)

    def replace_album_art(self):
        if self.busy or not self._selected_song:
            return
        picked = filedialog.askopenfilename(
            title="Choose replacement album art",
            filetypes=[
                ("Images", "*.png *.jpg *.jpeg *.bmp *.webp *.png_xbox *.dds"),
                ("All files", "*.*"),
            ],
        )
        if picked:
            self._apply_custom_art(self._selected_song, Path(picked))

    def _on_drop_art(self, event):
        if self.busy or not self._selected_song:
            return
        raw_items = self.root.tk.splitlist(event.data)
        for raw in raw_items:
            p = Path(raw.strip("{}"))
            if _is_art_file(p):
                self._apply_custom_art(self._selected_song, p)
                return
        self.log_message("–  Dropped file is not a supported album art image", "warn")

    def _apply_custom_art(self, song: dict, new_art: Path):
        song["custom_art"] = new_art
        item = song.get("item")
        if item and self.table.exists(item):
            self.table.item(item, values=self._song_values(song))
        self._render_art_preview(song)
        self.log_message(f"🖼  Queued album art {new_art.name} for {song['original'].name}", "info")

        artist = song.get("artist", "").strip()
        album = song.get("album", "").strip()
        if not (artist and album):
            return

        matches = [
            s
            for s in self.songs
            if s is not song
            and _artists_match(s.get("artist", ""), artist)
            and _albums_match(s.get("album", ""), album)
        ]
        if not matches:
            return

        if messagebox.askyesno(
            APP_NAME,
            f"Found {len(matches)} other track(s) from the same album:\n\n"
            f"{artist} – {album}\n\n"
            f"Would you like to apply “{new_art.name}” to those tracks as well?",
        ):
            for other in matches:
                other["custom_art"] = new_art
                other_item = other.get("item")
                if other_item and self.table.exists(other_item):
                    self.table.item(other_item, values=self._song_values(other))
            self.log_message(
                f"🖼  Queued album art {new_art.name} for {len(matches)} other track(s) on {artist} – {album}",
                "info",
            )

    def revert_album_art(self):
        if self.busy or not self._selected_song:
            return
        self._selected_song["custom_art"] = None
        item = self._selected_song.get("item")
        if item and self.table.exists(item):
            self.table.item(item, values=self._song_values(self._selected_song))
        self._render_art_preview(self._selected_song)
        self.log_message(f"↺  Reverted album art for {self._selected_song['original'].name}", "info")

    # ── Cleanup ────────────────────────────────────────────────────────────
    def _collect_import_dirs(self) -> list[Path]:
        dirs = set(self.import_dirs)
        for song in self.songs:
            yaml_path = song.get("yaml")
            if isinstance(yaml_path, Path):
                cur = yaml_path.parent
                while cur != cur.parent:
                    if cur.name.endswith("_import"):
                        dirs.add(cur)
                        break
                    cur = cur.parent
            orig = song.get("original")
            if isinstance(orig, Path):
                _, imp_dir = _import_stem_and_dir(orig)
                dirs.add(imp_dir)
        return sorted(dirs, key=lambda p: len(p.parts), reverse=True)

    def cleanup_import_dirs(self, log_result: bool = True) -> tuple[int, list[str]]:
        removed = 0
        errors = []
        for imp_dir in self._collect_import_dirs():
            if not imp_dir.exists():
                continue
            try:
                shutil.rmtree(imp_dir)
                removed += 1
                self.import_dirs.discard(imp_dir)
            except Exception as exc:
                errors.append(f"{imp_dir.name}: {exc}")
        if log_result and (removed or errors):
            if removed:
                self.events.put(("log", f"🧹  Cleaned up {removed} _import folder(s)", "ok"))
            for err in errors:
                self.events.put(("log", f"⚠  Cleanup failed for {err}", "warn"))
        return removed, errors

    def on_close(self):
        if self._quitting:
            return
        if self.busy:
            messagebox.showinfo(
                APP_NAME,
                "A background task is still running. Please wait for it to finish before quitting.",
            )
            return

        self._quitting = True
        self._set_busy(True, "Cleaning up _import folders…")

        def _quit_worker():
            removed, errors = self.cleanup_import_dirs(log_result=False)
            self.events.put(("quit_ready", removed, errors))

        threading.Thread(target=_quit_worker, daemon=True).start()

    # ── MusicBrainz UI / workers ───────────────────────────────────────────
    def mb_lookup_selected(self):
        if self.busy or not self.songs:
            return
        sel = self.table.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "Select a song in the table first.")
            return
        item = sel[0]
        song = next((s for s in self.songs if s.get("item") == item), None)
        if not song:
            return
        if not (song["artist"].strip() and song["track"].strip() and song["album"].strip()):
            messagebox.showwarning(
                APP_NAME,
                "Artist, Track and Album must all be filled in before a MusicBrainz lookup.",
            )
            return

        self._set_busy(True, "MusicBrainz lookup…")
        threading.Thread(target=self._mb_worker_one, args=(song,), daemon=True).start()

    def mb_lookup_all(self):
        if self.busy or not self.songs:
            return
        eligible = [
            s
            for s in self.songs
            if s["artist"].strip()
            and s["track"].strip()
            and s["album"].strip()
            and not str(s.get("track_number", "")).strip()
        ]
        skipped = sum(
            1
            for s in self.songs
            if s["artist"].strip()
            and s["track"].strip()
            and s["album"].strip()
            and str(s.get("track_number", "")).strip()
        )
        if not eligible:
            messagebox.showinfo(
                APP_NAME,
                "No songs need a track number (missing Artist/Track/Album, or already filled).",
            )
            return
        if skipped:
            self.log_message(f"ℹ  Skipping {skipped} song(s) that already have a track number", "info")

        groups = {}
        for s in eligible:
            key = _album_cache_key(s["artist"], s["album"])
            groups.setdefault(key, []).append(s)

        self._set_busy(True, f"MusicBrainz: 0 / {len(groups)} album(s)…")
        self.progress["maximum"] = max(len(groups), 1)
        self.progress["value"] = 0
        threading.Thread(target=self._mb_worker_all, args=(groups,), daemon=True).start()

    def mb_refresh_cache(self):
        if self.busy:
            return
        n = len(_mb_client._album_cache.get("albums", {}))
        if not messagebox.askyesno(
            APP_NAME,
            f"Clear the local MusicBrainz album cache ({n} album(s))?\n\n"
            f"Location: {MB_CACHE_FILE}\n\n"
            "The next lookup will re-fetch from MusicBrainz.",
        ):
            return
        _mb_client.clear_album_cache()
        self.log_message("✓  MusicBrainz album cache cleared", "ok")

    def _mb_worker_one(self, song):
        try:
            candidates = _mb_client.find_track_numbers(song["artist"], song["track"], song["album"])
            self.events.put(("mb_result", song, candidates, True))
        except Exception as exc:
            self.events.put(("log", f"✗  MusicBrainz error for {song['original'].name}: {exc}", "fail"))
            self.events.put(("mb_done",))

    def _mb_worker_all(self, groups: dict):
        total_albums = len(groups)
        completed = 0

        try:
            for key, songs in groups.items():
                sample = songs[0]
                artist, album = sample["artist"], sample["album"]
                try:
                    record = _mb_client.ensure_album(artist, album)
                    if record is None:
                        self.events.put(
                            ("log", f"–  No MusicBrainz album for {artist} / {album} ({len(songs)} song(s))", "warn")
                        )
                        for song in songs:
                            self.events.put(("mb_result", song, [], False))
                    else:
                        self.events.put(
                            (
                                "log",
                                f"ℹ  Album tracklist ready [{artist} / {album}] — "
                                f"{len(record.get('tracks') or [])} tracks, {len(songs)} song(s)",
                                "info",
                            )
                        )
                        for song in songs:
                            candidates = _mb_client.match_title_on_album(record, song["track"])
                            self.events.put(("mb_result", song, candidates, False))
                except Exception as exc:
                    self.events.put(
                        ("log", f"✗  MusicBrainz album error for {artist} / {album}: {exc}", "fail")
                    )
                    for song in songs:
                        self.events.put(("mb_result", song, [], False))

                completed += 1
                self.events.put(("progress", completed, total_albums))
                self.events.put(("status", f"MusicBrainz: {completed} / {total_albums} album(s)…"))
        finally:
            self.events.put(("mb_done",))

    def _resolve_mb_candidates(self, song, candidates):
        name = song["original"].name
        if not candidates:
            self.log_message(
                f"–  No MusicBrainz match for {name} ({song['artist']} – {song['track']} / {song['album']})",
                "warn",
            )
            return

        by_num = {}
        for c in candidates:
            by_num.setdefault(c["track_number"], []).append(c)

        if len(by_num) == 1:
            c = candidates[0]
            self._apply_track_number(song, c["track_number"])
            self.log_message(
                f"✓  MB  #{c['track_number']}  ←  {name}  [{c['artist']} – {c['title']} / {c['album']}]",
                "ok",
            )
            return

        choice = self._show_mb_chooser(song, candidates)
        if choice is None:
            self.log_message(f"–  Skipped ambiguous MB result for {name}", "warn")
            return
        self._apply_track_number(song, choice["track_number"])
        self.log_message(
            f"✓  MB  #{choice['track_number']}  ←  {name}  (chosen) [{choice['artist']} – {choice['title']} / {choice['album']}]",
            "ok",
        )

    def _show_mb_chooser(self, song, candidates):
        dlg = tk.Toplevel(self.root)
        dlg.title("MusicBrainz – choose match")
        dlg.configure(bg=COLORS["bg"])
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.geometry("640x360")
        dlg.minsize(480, 280)

        ttk.Label(
            dlg,
            text=f"Multiple matches for:\n{song['artist']} – {song['track']}\nAlbum: {song['album']}",
            style="TLabel",
            justify="left",
        ).pack(anchor="w", padx=16, pady=(16, 8))

        frame = ttk.Frame(dlg, style="Surface.TFrame")
        frame.pack(fill="both", expand=True, padx=16, pady=4)

        cols = ("num", "artist", "title", "album")
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="browse")
        for col, text, w, anc in [
            ("num", "#", 50, "center"),
            ("artist", "Artist", 160, "w"),
            ("title", "Title", 180, "w"),
            ("album", "Album", 200, "w"),
        ]:
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor=anc, stretch=(col != "num"))

        vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        id_to_cand = {}
        for c in candidates:
            iid = tree.insert("", "end", values=(c["track_number"], c["artist"], c["title"], c["album"]))
            id_to_cand[iid] = c

        if tree.get_children():
            tree.selection_set(tree.get_children()[0])

        result = {"value": None}

        def on_ok():
            sel = tree.selection()
            if sel:
                result["value"] = id_to_cand.get(sel[0])
            dlg.destroy()

        def on_cancel():
            result["value"] = None
            dlg.destroy()

        btn_row = ttk.Frame(dlg, padding=(16, 12))
        btn_row.pack(fill="x")
        ttk.Button(btn_row, text="Cancel", command=on_cancel, style="Ghost.TButton").pack(side="right", padx=(8, 0))
        ttk.Button(btn_row, text="Use selected", command=on_ok, style="Accent.TButton").pack(side="right")

        tree.bind("<Double-1>", lambda e: on_ok())
        dlg.protocol("WM_DELETE_WINDOW", on_cancel)
        self.root.wait_window(dlg)
        return result["value"]

    # ── File selection, drag-and-drop & async parallel import ──────────────
    def add_files(self):
        if self.busy:
            return
        picked = filedialog.askopenfilenames(
            title="Select CON files",
            filetypes=[
                ("Rock Band CON files", "*.rb3con *_rb3con *.con"),
                ("All files", "*.*"),
            ],
        )
        if picked:
            mode = "append" if self.songs else "replace"
            self.load_files([Path(p) for p in picked], mode=mode)

    def _on_drop_files(self, event):
        if self.busy:
            return
        raw_items = self.root.tk.splitlist(event.data)
        files = []
        for raw in raw_items:
            cleaned = raw.strip("{}")
            if not cleaned:
                continue
            p = Path(cleaned)
            if _is_con_file(p):
                files.append(p)

        if not files:
            self.log_message("–  Dropped items contained no supported CON files", "warn")
            return

        if self.songs:
            choice = messagebox.askyesnocancel(
                APP_NAME,
                f"Add {len(files)} dropped CON file(s) to the current list?\n\n"
                "• Yes: Append to existing songs\n"
                "• No: Replace current list\n"
                "• Cancel: Do nothing",
            )
            if choice is None:
                return
            mode = "append" if choice else "replace"
        else:
            mode = "replace"

        self.load_files(files, mode=mode)

    def load_files(self, files: list[Path], mode: str = "replace"):
        existing = {s["original"].resolve() for s in self.songs} if mode == "append" else set()
        unique_files = []
        seen = set()
        for p in files:
            if not _is_con_file(p):
                continue
            rp = p.resolve()
            if rp in existing or rp in seen:
                continue
            seen.add(rp)
            unique_files.append(p)

        if not unique_files:
            self.status.config(text="No new CON files to import")
            return

        if mode == "replace":
            self.songs.clear()
            self.import_dirs.clear()
            self._selected_song = None
            self._render_art_preview(None)
            self.table.delete(*self.table.get_children())
            self._clear_log()
            self.search_var.set("")
            parents = {p.parent.resolve() for p in unique_files}
            if len(parents) == 1:
                self.folder = unique_files[0].parent.resolve()
            else:
                try:
                    self.folder = Path(os.path.commonpath([str(x) for x in parents]))
                except ValueError:
                    self.folder = None
            self.folder_label.config(
                text=f"{len(unique_files)} selected file(s)",
                fg=COLORS["text"],
            )
        elif self.folder is None:
            self.folder = unique_files[0].parent.resolve()
            self.folder_label.config(text=str(self.folder), fg=COLORS["text"])

        self.progress["maximum"] = len(unique_files)
        self.progress["value"] = 0
        self._set_busy(True, f"Importing 0 / {len(unique_files)}…")
        threading.Thread(target=self.import_worker, args=(unique_files,), daemon=True).start()

    def choose_folder(self):
        if self.busy:
            return

        folder = filedialog.askdirectory(title="Select folder with CON files")
        if not folder:
            return

        self.folder = Path(folder)
        self.folder_label.config(text=str(self.folder), fg=COLORS["text"])

        self.songs.clear()
        self.import_dirs.clear()
        self._selected_song = None
        self._render_art_preview(None)
        self.table.delete(*self.table.get_children())
        self._clear_log()
        self.count_label.config(text="")
        self.search_var.set("")

        files = sorted(
            p
            for p in self.folder.rglob("*")
            if _is_con_file(p)
        )

        if not files:
            messagebox.showinfo(APP_NAME, "No CON files found in that folder.")
            self.status.config(text="No CON files found")
            return

        self.progress["maximum"] = len(files)
        self.progress["value"] = 0
        self._set_busy(True, f"Importing 0 / {len(files)}…")

        threading.Thread(target=self.import_worker, args=(files,), daemon=True).start()

    def _import_one(self, original: Path) -> tuple[dict, Path]:
        _, import_dir = _import_stem_and_dir(original)
        yaml_path = import_dir / "song.yml"

        if not yaml_path.is_file():
            old_import = None
            if import_dir.exists():
                old_import = import_dir.with_name(import_dir.name + "_previous")
                suffix = 1
                while old_import.exists():
                    old_import = import_dir.with_name(import_dir.name + f"_previous_{suffix}")
                    suffix += 1
                shutil.move(str(import_dir), str(old_import))

            try:
                result = subprocess.run(
                    ["onyx", "import", str(original.resolve())],
                    cwd=str(original.parent),
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if result.returncode != 0:
                    raise RuntimeError(result.stderr or result.stdout or "Onyx import failed.")

                deadline = time.monotonic() + IMPORT_TIMEOUT
                while time.monotonic() < deadline:
                    if yaml_path.is_file():
                        break
                    if import_dir.exists():
                        matches = list(import_dir.rglob("song.yml"))
                        if matches:
                            yaml_path = matches[0]
                            break
                    time.sleep(IMPORT_INTERVAL)

                if not yaml_path.is_file():
                    raise FileNotFoundError(f"No song.yml appeared in {import_dir}")

                if old_import and old_import.exists():
                    shutil.rmtree(old_import)
            except Exception:
                if old_import and old_import.exists():
                    if import_dir.exists():
                        shutil.rmtree(import_dir)
                    shutil.move(str(old_import), str(import_dir))
                raise

        if not yaml_path.is_file():
            matches = list(import_dir.rglob("song.yml"))
            if not matches:
                raise FileNotFoundError(f"No song.yml found in {import_dir}")
            yaml_path = matches[0]

        with yaml_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        metadata = data.get("metadata") or {}
        art_file = str(metadata.get("file-album-art", "") or "")
        art_path = _resolve_art_path(yaml_path, art_file)

        song = {
            "original": original,
            "yaml": yaml_path,
            "artist": str(metadata.get("artist", "") or ""),
            "track": str(metadata.get("title", "") or ""),
            "album": str(metadata.get("album", "") or ""),
            "track_number": str(metadata.get("track-number", "") or ""),
            "genre": str(metadata.get("genre", "") or ""),
            "author": str(metadata.get("author", "") or ""),
            "year": str(metadata.get("year", "") or ""),
            "art_file": art_file,
            "art_path": art_path,
            "custom_art": None,
            "item": None,
        }
        song["baseline"] = _metadata_snapshot(song)
        return song, import_dir

    def import_worker(self, files):
        completed = 0
        total = len(files)
        try:
            with ThreadPoolExecutor(max_workers=MAX_IMPORT_WORKERS) as pool:
                futures = {pool.submit(self._import_one, f): f for f in files}
                for fut in as_completed(futures):
                    original = futures[fut]
                    try:
                        song, import_dir = fut.result()
                        self.import_dirs.add(import_dir)
                        self.events.put(("song", song))
                        self.events.put(("log", f"✓  Imported  {original.name}", "ok"))
                    except Exception as exc:
                        self.events.put(("log", f"✗  FAILED  {original.name}: {exc}", "fail"))

                    completed += 1
                    self.events.put(("progress", completed, total))
                    self.events.put(("status", f"Importing {completed} / {total}…"))
        finally:
            self.events.put(("import_done",))

    # ── Event polling ──────────────────────────────────────────────────────
    def poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]

                if kind == "song":
                    song = event[1]
                    self.songs.append(song)
                    if self._filter:
                        haystack = " ".join(str(v) for v in self._song_values(song)).lower()
                        if self._filter not in haystack:
                            continue

                    tag = "even" if len(self.table.get_children()) % 2 == 0 else "odd"
                    item = self.table.insert("", "end", values=self._song_values(song), tags=(tag,))
                    song["item"] = item

                elif kind == "log":
                    msg = event[1]
                    tag = event[2] if len(event) > 2 else "info"
                    self.log_message(msg, tag)

                elif kind == "progress":
                    self.progress["value"] = event[1]

                elif kind == "status":
                    self.status.config(text=event[1])

                elif kind == "import_done":
                    self._set_busy(False)
                    n = len(self.songs)
                    self.status.config(text=f"Loaded {n} song{'s' if n != 1 else ''}")
                    self.count_label.config(text=f"{n} song{'s' if n != 1 else ''}" if n else "")
                    self.progress["value"] = 0

                elif kind == "mb_result":
                    song, candidates, is_single = event[1], event[2], event[3]
                    self._resolve_mb_candidates(song, candidates)
                    if is_single:
                        self.events.put(("mb_done",))

                elif kind == "mb_done":
                    self._set_busy(False, "Ready")
                    self.progress["value"] = 0

                elif kind == "save_done":
                    self._set_busy(False, "Ready")
                    self._refresh_table()
                    if self._selected_song:
                        self._selected_song["custom_art"] = None
                        self._render_art_preview(self._selected_song)
                    messagebox.showinfo(APP_NAME, event[1])

                elif kind == "save_failed":
                    self._set_busy(False, "Save failed")
                    messagebox.showerror(APP_NAME, event[1])

                elif kind == "quit_ready":
                    removed, errors = event[1], event[2]
                    if errors:
                        messagebox.showwarning(
                            APP_NAME,
                            f"Cleaned up {removed} _import folder(s), but some could not be removed:\n"
                            + "\n".join(errors),
                        )
                    self.root.destroy()
                    return

        except queue.Empty:
            pass

        self.root.after(100, self.poll_events)

    # ── Inline editing ─────────────────────────────────────────────────────
    def edit_cell(self, event):
        if self.busy:
            return
        if self.table.identify("region", event.x, event.y) != "cell":
            return
        item = self.table.identify_row(event.y)
        column = self.table.identify_column(event.x)
        if not item or not column:
            return

        col_index = int(column[1:]) - 1
        col_name = self.table["columns"][col_index]
        if col_name == "filename":
            return

        bbox = self.table.bbox(item, column)
        if not bbox:
            return

        x, y, width, height = bbox
        old_value = self.table.set(item, col_name)

        editor = tk.Entry(
            self.table,
            font=("Segoe UI", 10),
            bg=COLORS["surface2"],
            fg=COLORS["text"],
            insertbackground=COLORS["accent"],
            relief="flat",
            highlightthickness=2,
            highlightbackground=COLORS["accent"],
            highlightcolor=COLORS["accent"],
        )
        editor.insert(0, old_value)
        editor.place(x=x, y=y, width=width, height=height)
        editor.focus_set()
        editor.select_range(0, "end")

        finished = False

        def finish(_event=None):
            nonlocal finished
            if finished:
                return
            finished = True

            value = editor.get().strip()
            editor.destroy()

            if col_name == "track_number" and value:
                try:
                    number = int(value)
                    if number < 1:
                        raise ValueError()
                    value = str(number)
                except ValueError:
                    messagebox.showwarning(APP_NAME, "Track number must be a positive whole number.")
                    return

            if col_name == "year" and value:
                if not re.fullmatch(r"\d{4}", value):
                    messagebox.showwarning(APP_NAME, "Year must be a 4-digit number (e.g., 2008).")
                    return

            for song in self.songs:
                if song.get("item") == item:
                    song[col_name] = value
                    self.table.item(item, values=self._song_values(song))
                    break

        editor.bind("<Return>", finish)
        editor.bind("<FocusOut>", finish)
        editor.bind("<Escape>", lambda e: editor.destroy())

    # ── Save / async parallel rebuild + cleanup ────────────────────────────
    def save_all(self):
        if self.busy or not self.songs:
            return

        for song in self.songs:
            value = song["track_number"].strip()
            if value:
                try:
                    if int(value) < 1:
                        raise ValueError()
                except ValueError:
                    messagebox.showwarning(APP_NAME, f"Invalid track number for {song['original'].name}")
                    return

            year_val = song["year"].strip()
            if year_val and not re.fullmatch(r"\d{4}", year_val):
                messagebox.showwarning(APP_NAME, f"Invalid year for {song['original'].name}")
                return

        dirty_songs = [s for s in self.songs if _is_song_dirty(s)]
        if not dirty_songs:
            messagebox.showinfo(
                APP_NAME,
                "No changes to save — all loaded CON files are unchanged.",
            )
            return

        skipped = len(self.songs) - len(dirty_songs)
        skip_note = (
            f"Skipping {skipped} unchanged file(s).\n"
            if skipped
            else ""
        )
        confirmed = messagebox.askyesno(
            APP_NAME,
            f"Rebuild and overwrite {len(dirty_songs)} modified CON file(s)?\n"
            f"{skip_note}\n"
            "Backups are kept until every replacement succeeds.\n"
            "_import folders will be deleted after saving.",
            icon="warning",
        )
        if not confirmed:
            return

        self._set_busy(True, "Building songs…")
        self.progress["maximum"] = len(dirty_songs)
        self.progress["value"] = 0

        threading.Thread(target=self.save_worker, args=(dirty_songs,), daemon=True).start()

    def _build_one(self, song: dict) -> Path:
        yaml_path = song["yaml"]

        with yaml_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        metadata = data.setdefault("metadata", {})
        metadata["artist"] = song["artist"]
        metadata["title"] = song["track"]
        metadata["album"] = song["album"]
        metadata["genre"] = song["genre"]
        metadata["author"] = song["author"]

        track_number = song["track_number"].strip()
        if track_number:
            metadata["track-number"] = int(track_number)
        else:
            metadata.pop("track-number", None)

        year_val = song["year"].strip()
        if year_val:
            metadata["year"] = int(year_val)
        else:
            metadata.pop("year", None)

        custom_art = song.get("custom_art")
        if custom_art and Path(custom_art).is_file():
            custom_art = Path(custom_art)
            target_xbox = yaml_path.parent / "cover.png_xbox"
            target_png = yaml_path.parent / "cover.png"

            if custom_art.suffix.lower() == ".png_xbox":
                shutil.copy2(custom_art, target_xbox)
                _run_albumart("decode", target_xbox, target_png)
            else:
                _run_albumart("encode", custom_art, target_xbox)
                _run_albumart("decode", target_xbox, target_png)

            metadata["file-album-art"] = target_png.name
            song["art_file"] = target_png.name
            song["art_path"] = target_png

        global_section = data.get("global")
        if isinstance(global_section, dict):
            global_section.pop("magma", None)

        targets_section = data.setdefault("targets", {})
        if not isinstance(targets_section, dict):
            targets_section = {}
            data["targets"] = targets_section

        rb3_target = targets_section.setdefault("rb3", {})
        if not isinstance(rb3_target, dict):
            rb3_target = {}
            targets_section["rb3"] = rb3_target

        rb3_target.setdefault("game", "rb3")
        rb3_target["magma"] = "try"

        with yaml_path.open("w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)

        output = song["original"].with_name(song["original"].stem + "_chilliconcarne_rebuilt.rb3con")
        if output.exists():
            output.unlink()

        result = subprocess.run(
            ["onyx", "build", str(yaml_path), "--target", "rb3", "--to", str(output)],
            cwd=str(yaml_path.parent),
            capture_output=True,
            text=True,
            timeout=600,
        )

        combined_output = "\n".join(p for p in (result.stdout, result.stderr) if p)
        if combined_output.strip():
            for line in combined_output.strip().splitlines():
                line = line.strip()
                if not line:
                    continue
                lower = line.lower()
                if any(k in lower for k in ("warning", "falling back", "magma error", "process exited with code")):
                    self.events.put(("log", f"⚠  {song['original'].name}: {line}", "warn"))
                else:
                    self.events.put(("log", f"   {song['original'].name}: {line}", "info"))

        if result.returncode != 0:
            raise RuntimeError(
                f"Build failed for {song['original'].name}:\n"
                + (combined_output or "Unknown error")
            )

        if not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError(f"Build output missing or empty for {song['original'].name}")

        return output

    @staticmethod
    def _backup_target_for(backup_root: Path, base_folder: Path | None, original: Path) -> Path:
        resolved = original.resolve()
        if base_folder is not None:
            try:
                relative = resolved.relative_to(base_folder.resolve())
                return backup_root / relative
            except ValueError:
                pass
        digest = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:10]
        return backup_root / f"{digest}_{original.name}"

    def save_worker(self, songs_to_save: list[dict] | None = None):
        target_songs = list(songs_to_save) if songs_to_save is not None else [s for s in self.songs if _is_song_dirty(s)]
        if not target_songs:
            self.events.put(("save_done", "No modified CON files to rebuild."))
            return

        backup_root = (self.folder or target_songs[0]["original"].parent) / (
            ".chilliconcarne_backup_" + time.strftime("%Y%m%d_%H%M%S")
        )
        backups = {}
        outputs = {}
        replaced = []

        try:
            backup_root.mkdir(parents=True, exist_ok=True)

            for song in target_songs:
                original = song["original"]
                backup = self._backup_target_for(backup_root, self.folder, original)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(original, backup)
                backups[original] = backup

            total = len(target_songs)
            completed = 0

            with ThreadPoolExecutor(max_workers=MAX_BUILD_WORKERS) as pool:
                futures = {pool.submit(self._build_one, s): s for s in target_songs}
                for fut in as_completed(futures):
                    song = futures[fut]
                    output = fut.result()
                    outputs[song["original"]] = output
                    completed += 1
                    self.events.put(("log", f"✓  Built {completed}/{total}  {song['original'].name}", "ok"))
                    self.events.put(("progress", completed, total))
                    self.events.put(("status", f"Building {completed} / {total}…"))

            for original, output in outputs.items():
                os.replace(output, original)
                replaced.append(original)

            for song in target_songs:
                song["custom_art"] = None
                song["baseline"] = _metadata_snapshot(song)

            shutil.rmtree(backup_root, ignore_errors=True)
            self.cleanup_import_dirs(log_result=True)

            self.events.put(
                (
                    "save_done",
                    f"Successfully rebuilt, replaced {len(replaced)} modified CON file(s), and cleaned up _import folders!",
                )
            )

        except Exception as exc:
            rollback_errors = []
            for original in reversed(replaced):
                try:
                    shutil.copy2(backups[original], original)
                except Exception as rollback_exc:
                    rollback_errors.append(f"{original.name}: {rollback_exc}")

            for output in outputs.values():
                try:
                    if output.exists():
                        output.unlink()
                except OSError:
                    pass

            message = f"Save failed:\n{exc}"
            if rollback_errors:
                message += (
                    "\n\nIMPORTANT: Some originals could not be restored."
                    "\nBackups retained at:\n"
                    + str(backup_root)
                    + "\n\n"
                    + "\n".join(rollback_errors)
                )
            else:
                shutil.rmtree(backup_root, ignore_errors=True)

            self.events.put(("save_failed", message))


def main():
    root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    app = App(root)
    try:
        root.mainloop()
    finally:
        if not app._quitting:
            with suppress(Exception):
                app.cleanup_import_dirs(log_result=False)


if __name__ == "__main__":
    main()