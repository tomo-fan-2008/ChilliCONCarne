# ChilliCONCarne

A GUI for easily editing Rock Band CON file info (artist, track, album, track number, genre, author, year) plus album art, powered by the [Onyx](https://github.com/mtolly/onyx) toolkit.

ChilliCONCarne imports CON files, reads the metadata from each file's generated `song.yml`, and lets you edit that metadata in a table. When you save, every CON is rebuilt with Onyx and the original file is replaced with the rebuilt output.

## Features

- **Import CON files** — supported extensions: `.rb3con`, `_rb3con`, `.con`.
  - `➕ Add files` — pick specific CON files.
  - `📁 Choose folder` — open a folder (scanned recursively) containing CON files.
  - Drag & drop CON files onto the window (requires [tkinterdnd2](https://pypi.org/project/tkinterdnd2/), optional).
- **Edit metadata in a GUI** — double-click any cell except *Original file* to edit it in place.
  - Track number must be a positive whole number.
  - Year must be a 4-digit number (e.g., `2008`).
  - Columns: Original file, Artist, Track, Album, `#` (track number), Genre, Author, Year.
- **Album art** — select a song (click its row) to preview the album's art.
  - `🖼 Replace album art` — choose a `.png`/`.jpg`/`.jpeg`/`.bmp`/`.webp` image via the dialog, or drag & drop an image onto the Album Art panel.
  - `↺ Revert art` — restore the art from the song's YAML.
- **MusicBrainz track-number lookup** (optional, requires internet):
  - `🎵 MB lookup` — look up the selected row.
  - `Autofill track #s` — one lookup per album, then match all of its tracks.
  - `↻ Refresh MB cache` — clear the local album cache.
- **Save & Overwrite** (`🔥`) — rebuild all loaded CON files with Onyx and replace the originals.

## Dependencies

### [Onyx](https://github.com/mtolly/onyx/releases) (required)

Download the release for your OS from <https://github.com/mtolly/onyx/releases>, extract it, and install `onyx` to (add it to) your `PATH`. Verify with:

```console
onyx
```

ChilliCONCarne calls Onyx as a subprocess:

- `onyx import <file>` while loading a CON (creates a `<name>_import` folder with `song.yml`).
- `onyx build <yaml> --target rb3 --to <output>` when saving.

### Python (required)

- Python 3.10+ with tkinter (usually included with the installer).
- PyYAML (`pip install pyyaml`).

### Optional

- [tkinterdnd2](https://pypi.org/project/tkinterdnd2/) — enables drag & drop of CON files into the GUI.
- [Pillow](https://pypi.org/project/Pillow/) — enables album art previews for any supported image and saves a replacement image as PNG. Without it, PNG files are still previewed, and a replacement image is copied keeping its original extension.
- Internet access for MusicBrainz lookups (cache: `~/.chilliconcarne/mb_album_cache.json`).

## Installation

1. Install Onyx from <https://github.com/mtolly/onyx/releases> and make sure `onyx` is installed to (available on) your `PATH`.
2. Get this repository.
3. Create a virtual environment and activate it:
   - Windows: `python -m venv .venv`, then `.\.venv\Scripts\Activate.ps1`
   - Linux/macOS: `python -m venv .venv`, then `source .venv/bin/activate`
4. Install the Python dependencies: `python -m pip install -r requirements.txt` (PyYAML). Optionally `python -m pip install tkinterdnd2 Pillow`.
5. Run: `python ChilliCONCarne.py`.

## Usage

1. Run `python ChilliCONCarne.py`. The main window opens.
2. Load CON files:
   - `➕ Add files` — select specific `.rb3con` / `_rb3con` / `.con` files.
   - `📁 Choose folder` — open a folder containing CON files (scanned recursively).
   - Or drag & drop CON files onto the window.

   Each CON is imported with Onyx; the GUI reads the metadata from the generated `song.yml` and lists each song in a table (Original file | Artist | Track | Album | `#` | Genre | Author | Year).
3. Edit: double-click a cell (except *Original file*) to edit it in place. Track numbers must be positive whole numbers; years must be 4 digits (e.g., `2008`).
4. Album art: click a row to select its song and show the album's art in the Album Art panel. Use `🖼 Replace album art` (dialog or drag & drop an image) and `↺ Revert art` to restore the original art from the YAML. A replacement is written next to `song.yml` (as a PNG when Pillow is installed, otherwise with its original extension) and recorded in the YAML's `file-album-art`.
5. Fill in missing track numbers (optional, needs internet):
   - Select a row and click `🎵 MB lookup` (requires Artist, Track and Album to be filled in).
   - Or click `Autofill track #s` to look up every eligible song, grouped by album.
6. Save: click `🔥 Save & Overwrite`, confirm, then wait for the rebuild.

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+O` | Choose folder |
| `Ctrl+S` | Save & overwrite |
| `Ctrl+F` | Focus search |

## Notes

- Supported CON extensions: `.rb3con`, `_rb3con`, `.con`.
- Onyx must be installed and on `PATH`; the app invokes it via `subprocess` with argument lists, so paths with spaces are handled.
- Before overwriting, originals are copied to a `.chilliconcarne_backup_<timestamp>` folder. On success the backup folder is removed; on failure originals are restored and the backup folder is kept.
- `_import` folders created during import are removed after a successful save.
- The search box filters rows by artist, track, album, genre, author, year or filename.
