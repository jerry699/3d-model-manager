# ModBox — 3D Model Manager

A desktop 3D print model manager for macOS. Import, preview, organize STL/OBJ/3MF files, and send models to OrcaSlicer or BambuStudio with one click.

## Features

- **Multi-format import** — STL, OBJ, 3MF with batch drag-and-drop
- **3D real-time preview** — Fullscreen viewer with rotate/zoom/wireframe, powered by Three.js
- **Collections & folders** — Organize models by collections and sub-folders, collapsible sidebar
- **Print parameter management** — Store printer, layer height, nozzle, filament settings per model
- **Geometry cache** — Server-side 3MF parsing with binary geometry cache for instant reload on revisit
- **Content-addressed storage** — Files stored by SHA256 hash, automatic deduplication
- **NAS network storage** — WebDAV / SMB mount support for remote file browsing and import
- **Trash bin** — Deleted models go to trash, recoverable or permanently deletable
- **One-click slice** — Send to OrcaSlicer or BambuStudio via right-click menu
- **Export/Import backup** — Full ZIP backup with all models and metadata

## Quick Start

### Development mode (browser)

```bash
python3 server.py
# Open http://localhost:8765
```

### Desktop app

```bash
pip install pywebview
python3 desktop.py
```

### Build macOS DMG

```bash
pip install pyinstaller pywebview
pyinstaller ModBox.spec

# Create DMG
cd dist
hdiutil create -volname "ModBox" -srcfolder "MOD BOX.app" -ov -format UDZO "ModBox.dmg"
```

## Project Structure

```
ModBox/
  server.py          # HTTP server: file serving, SQLite storage, 3MF pre-processing
  index.html         # Single-page frontend (HTML/CSS/JS + Three.js)
  desktop.py         # pywebview macOS native wrapper
  ModBox.spec        # PyInstaller packaging config
  assets/            # JavaScript libraries (Three.js, OrbitControls, etc.)
```

## Data Storage

- **Models & metadata** — SQLite at `~/.modbox/data/modbox.db`
- **Thumbnails & geometry cache** — SQLite at `~/.modbox/data/thumbs.db`
- **Model files** — Content-addressed by SHA256 at `~/.modbox/data/files/{hash}.{ext}`
- Config directory can be changed via config.json in the app root directory

## Dependencies

- Python 3.9+
- [pywebview](https://github.com/r0x0r/pywebview) (for desktop app)
- [PyInstaller](https://github.com/pyinstaller/pyinstaller) (for packaging)

## Architecture

- **Frontend**: Vanilla HTML/CSS/JS with Three.js for 3D rendering. Web Workers for STL/3MF/OBJ parsing (non-blocking). IndexedDB for local file caching.
- **Backend**: Python's built-in `http.server` with `ThreadingHTTPServer`. SQLite via sqlite3 module. Content-addressed file storage by SHA256.
- **Caching**: Three-layer — in-memory (THUMBS/FILE_STORE) → IndexedDB (session-persistent) → SQLite server (disk-persistent). Geometry cache as binary BLOB in separate database (WAL mode, no lock contention).

## License

MIT License — see [LICENSE](LICENSE)
