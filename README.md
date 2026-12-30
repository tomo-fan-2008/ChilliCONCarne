# ChilliCONCarne

A GUI for easily editing Rock Band CON file info (artist, track, album, track number, genre, author, year) plus album art, powered by the [Onyx](https://github.com/mtolly/onyx) toolkit.

ChilliCONCarne imports CON files, reads the metadata from each file's generated `song.yml`, and lets you edit that metadata in a table. When you save, only modified CON files (or those with replacement album art) are rebuilt with Onyx and replace the originals; unchanged files are skipped.

## Features

- **Import CON files** — supported extensions: `.rb3con`, `_rb3con`, `.con`.
  - `➕ Add files` — pick specific CON files.
  - `📁 Choose folder` — open a folder (scanned recursively) containing CON files.
  - Drag & drop CON files onto the window (requires [tkinterdnd2](https://pypi.org/project/tkinterdnd2/), optional).
- **Edit metadata in a GUI** — double-click any cell except *Original file* to edit it in place. Modified rows are marked with `* `.
  - Track number must be a positive whole number.
  - Year must be a 4-digit number (e.g., `2008`).
  - Columns: Original file, Artist, Track, Album, `#` (track number), Genre, Author, Year.
- **Album art** — select a song (click its row) to preview the album's art.
  - `🖼 Replace album art` — choose a `.png`/`.jpg`/`.jpeg`/`.bmp`/`.webp`/`.png_xbox`/`.dds` image via the dialog, or drag & drop an image onto the Album Art panel.
  - `↺ Revert art` — restore the art from the song's YAML.
- **MusicBrainz track-number lookup** (optional, requires internet):
  - `🎵 MB lookup` — look up the selected row.
  - `Autofill track #s` — one lookup per album, then match all of its tracks.
  - `↻ Refresh MB cache` — clear the local album cache.
- **Save & Overwrite** (`🔥`) — rebuild only modified CON files (and those with pending album art replacements) with Onyx, skip unchanged files, and replace the originals.

## Dependencies

### [Onyx](https://github.com/mtolly/onyx/releases) (required)

Download the release for your OS from <https://github.com/mtolly/onyx/releases>, extract it, and install `onyx` to (add it to) your `PATH`. Verify with:

```console
onyx
```

ChilliCONCarne calls Onyx as a subprocess:

- `onyx import <file>` while loading a CON (creates a `<name>_import` folder with `song.yml`).
- `onyx build <yaml> --target rb3 --to <output>` when saving modified files.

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
3. Install the Python dependencies: `python -m pip install -r requirements.txt` (PyYAML). Optionally `python -m pip install tkinterdnd2 Pillow`.
4. Run `run.bat` (Windows) or `python ChilliCONCarne.py`.

## Usage

1. Run `run.bat` (Windows) or `python ChilliCONCarne.py`. The main window opens.
2. Load CON files:
   - `➕ Add files` — select specific `.rb3con` / `_rb3con` / `.con` files.
   - `📁 Choose folder` — open a folder containing CON files (scanned recursively).
   - Or drag & drop CON files onto the window.

   Each CON is imported with Onyx; the GUI reads the metadata from the generated `song.yml` and lists each song in a table (Original file | Artist | Track | Album | `#` | Genre | Author | Year).
3. Edit: double-click a cell (except *Original file*) to edit it in place. Modified rows are prefixed with `* `. Track numbers must be positive whole numbers; years must be 4 digits (e.g., `2008`).
4. Album art: click a row to select its song and show the album's art in the Album Art panel. Use `🖼 Replace album art` (dialog or drag & drop an image) and `↺ Revert art` to restore the original art from the YAML. A replacement is written next to `song.yml` (as a PNG when Pillow is installed, otherwise with its original extension) and recorded in the YAML's `file-album-art`.
5. Fill in missing track numbers (optional, needs internet):
   - Select a row and click `🎵 MB lookup` (requires Artist, Track and Album to be filled in).
   - Or click `Autofill track #s` to look up every eligible song, grouped by album.
6. Save: click `🔥 Save & Overwrite`, confirm (unchanged files are skipped), then wait for the rebuild.

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+O` | Choose folder |
| `Ctrl+S` | Save & overwrite |
| `Ctrl+F` | Focus search |
| `F5` | Clear list |

## Notes

- Supported CON extensions: `.rb3con`, `_rb3con`, `.con`.
- Unchanged files are not re-exported; baselines reset after a successful save.
- Pressing `F5` clears the loaded list (with a confirmation prompt if there are unsaved changes).
- Onyx must be installed and on `PATH`; the app invokes it via `subprocess` with argument lists, so paths with spaces are handled.
- Before overwriting, modified originals are copied to a `.chilliconcarne_backup_<timestamp>` folder. On success the backup folder is removed; on failure originals are restored and the backup folder is kept.
- `_import` folders created during import are removed after a successful save.
- The search box filters rows by artist, track, album, genre, author, year or filename.
