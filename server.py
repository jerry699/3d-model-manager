#!/usr/bin/env python3
"""
3D Model Manager - Local Bridge Server
Serves web app, SQLite storage, file serving, and 3MF pre-processing.
Usage: python3 server.py [port]
"""
import http.server, json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.parse, zipfile, re, hashlib
from pathlib import Path

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
ROOT = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).parent
DEFAULT_DATA_DIR = Path.home() / ".modbox" / "data"
CONFIG_PATH = ROOT / "config.json"
_data_dir_from_config = None
try:
    if CONFIG_PATH.exists():
        import json as _j
        _cfg = _j.loads(CONFIG_PATH.read_text())
        _data_dir_from_config = _cfg.get("data_dir")
except: pass

DATA_DIR = Path(_data_dir_from_config) if _data_dir_from_config else DEFAULT_DATA_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "modbox.db"
THUMBS_DB_PATH = DATA_DIR / "thumbs.db"

SLICER_PATHS = {"orcaslicer":"/Applications/OrcaSlicer.app","bambustudio":"/Applications/BambuStudio.app"}
MAX_UPLOAD_SIZE = 1024 * 1024 * 1024
CHUNK_SIZE = 64 * 1024

# ─── Databases (thread-safe) ─────────────
_db_local = threading.local()

def get_db():
    if not hasattr(_db_local, "conn") or _db_local.conn is None:
        _db_local.conn = sqlite3.connect(str(DB_PATH), timeout=30)
        _db_local.conn.row_factory = sqlite3.Row
        _db_local.conn.execute("PRAGMA journal_mode=WAL")
        _db_local.conn.execute("PRAGMA busy_timeout=30000")
    return _db_local.conn

def get_thumbs_db():
    if not hasattr(_db_local, "thumbs_conn") or _db_local.thumbs_conn is None:
        _db_local.thumbs_conn = sqlite3.connect(str(THUMBS_DB_PATH), timeout=30)
        _db_local.thumbs_conn.row_factory = sqlite3.Row
        _db_local.thumbs_conn.execute("PRAGMA journal_mode=WAL")
        _db_local.thumbs_conn.execute("PRAGMA busy_timeout=30000")
    return _db_local.thumbs_conn

def init_db():
    conn = get_db(); c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS models (id INTEGER PRIMARY KEY,title TEXT NOT NULL,format TEXT NOT NULL,size TEXT DEFAULT '',date TEXT DEFAULT '',tags TEXT DEFAULT '[]',printed INTEGER DEFAULT 0,emoji TEXT DEFAULT '',shape TEXT DEFAULT 'box',collection TEXT DEFAULT '',folder TEXT DEFAULT '',nas_url TEXT DEFAULT '',deleted_at TEXT,file_hash TEXT);
        CREATE TABLE IF NOT EXISTS print_params (model_id INTEGER PRIMARY KEY,printer TEXT DEFAULT '',layer_height TEXT DEFAULT '',nozzle TEXT DEFAULT '',filament TEXT DEFAULT '',infill TEXT DEFAULT '',support TEXT DEFAULT '',notes TEXT DEFAULT '',print_time TEXT DEFAULT '',customs TEXT DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS adjustments (model_id INTEGER PRIMARY KEY,data TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS files (hash TEXT PRIMARY KEY,format TEXT NOT NULL,size INTEGER NOT NULL,created_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
    """)
    # Ensure file_hash column exists (for existing databases)
    try: c.execute("ALTER TABLE models ADD COLUMN file_hash TEXT")
    except: pass
    conn.commit(); return conn

def init_thumbs_db():
    conn = get_thumbs_db(); c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS thumbs_v2 (file_hash TEXT PRIMARY KEY,data_url TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS geom_v2 (file_hash TEXT PRIMARY KEY,data BLOB NOT NULL);
    """)
    conn.commit(); return conn

init_db(); init_thumbs_db()

# ─── Startup migration: thumbs.db to file_hash indexing ──
def _migrate_thumbs_to_hash():
    """Migrate thumbs/geom tables from model_id to file_hash indexing"""
    tc = get_thumbs_db().cursor()
    try:
        # Check if old thumbs table exists and has data, migrate to v2
        old_count = tc.execute("SELECT COUNT(*) FROM thumbs").fetchone()[0]
        if old_count > 0:
            existing = tc.execute("SELECT file_hash FROM thumbs_v2 LIMIT 1").fetchone()
            if not existing or not existing[0]:
                rows = tc.execute("SELECT t.model_id, t.data_url, m.file_hash FROM thumbs t LEFT JOIN models m ON t.model_id=m.id").fetchall()
                migrated = 0
                for r in rows:
                    if r["file_hash"]:
                        tc.execute("INSERT OR IGNORE INTO thumbs_v2 (file_hash, data_url) VALUES (?,?)",
                                  (r["file_hash"], r["data_url"]))
                        migrated += 1
                print(f"  THUMBS MIGRATED: {migrated}/{old_count} entries", flush=True)
    except: pass
    try:
        old_gc = tc.execute("SELECT COUNT(*) FROM geom").fetchone()[0]
        if old_gc > 0:
            existing = tc.execute("SELECT file_hash FROM geom_v2 LIMIT 1").fetchone()
            if not existing or not existing[0]:
                rows = tc.execute("SELECT g.model_id, g.data, m.file_hash FROM geom g LEFT JOIN models m ON g.model_id=m.id").fetchall()
                migrated = 0
                for r in rows:
                    if r["file_hash"]:
                        tc.execute("INSERT OR IGNORE INTO geom_v2 (file_hash, data) VALUES (?,?)",
                                  (r["file_hash"], r["data"]))
                        migrated += 1
                print(f"  GEOM MIGRATED: {migrated}/{old_gc} entries", flush=True)
    except: pass
    get_thumbs_db().commit()

_migrate_thumbs_to_hash()

# ─── Startup migration: hash-addressed files ──────────
def _migrate_to_hash_storage():
    files_dir = DATA_DIR / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    c = get_db().cursor()
    for f in sorted(DATA_DIR.iterdir(), key=lambda p: p.stat().st_mtime):
        if not f.is_file() or f.suffix.lower() not in (".stl", ".3mf", ".obj"):
            continue
        if f.parent == files_dir:
            continue
        mid = f.stem
        row = c.execute("SELECT file_hash FROM models WHERE id=?", (int(mid),)).fetchone()
        if row and row["file_hash"]:
            try: f.unlink()
            except: pass
            continue
        sha = hashlib.sha256()
        with open(f, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk: break
                sha.update(chunk)
        h = sha.hexdigest()
        ext = f.suffix.lower()
        dest = files_dir / f"{h}{ext}"
        if not dest.exists():
            import shutil; shutil.move(str(f), str(dest))
        else:
            f.unlink()
        c.execute("INSERT OR IGNORE INTO files (hash, format, size) VALUES (?,?,?)",
                  (h, ext.lstrip("."), dest.stat().st_size))
        c.execute("UPDATE models SET file_hash=? WHERE id=?", (h, int(mid)))
        print(f"  MIGRATED {f.name} -> files/{h}{ext}", flush=True)
    get_db().commit()

_migrate_to_hash_storage()

# ─── 启动时后台预处理队列 ────────────────
import threading as _t, time as _time, struct as _s
def _process_geom_queue():
    """扫描所有 .3mf 文件，逐个构建几何体缓存"""
    while True:
        try:
            scan_dirs = [DATA_DIR]
            files_sub = DATA_DIR / "files"
            if files_sub.exists():
                scan_dirs.append(files_sub)
            for f in sorted([p for d in scan_dirs for p in d.iterdir() if p.is_file() and p.suffix.lower() == ".3mf"],
                          key=lambda p: p.stat().st_mtime):
                sha = f.stem
                c = get_db().cursor()
                row = c.execute("SELECT id FROM models WHERE file_hash=?", (sha,)).fetchone()
                if not row:
                    continue
                tc = get_thumbs_db().cursor()
                already = tc.execute("SELECT 1 FROM geom_v2 WHERE file_hash=?", (sha,)).fetchone()
                if already:
                    continue
                print(f"  [队列] 预处理 {f.name}...", flush=True)
                meshes = _extract_3mf_geometry(f)
                if meshes:
                    buf = bytearray()
                    buf += _s.pack("<I", len(meshes))
                    for m in meshes:
                        pos = m["positions"]; idx = m["indices"]; tf = m.get("transform")
                        buf += _s.pack("<I", len(pos)//3)
                        buf += _s.pack(f"<{len(pos)}f", *pos)
                        buf += _s.pack("<I", len(idx))
                        if idx: buf += _s.pack(f"<{len(idx)}I", *idx)
                        buf += _s.pack("<B", 1 if tf else 0) + _s.pack("<BBB", 0, 0, 0)
                        if tf: buf += _s.pack(f"<{len(tf)}f", *tf)
                    sha = f.stem
                    c2 = get_thumbs_db().cursor()
                    c2.execute("INSERT OR REPLACE INTO geom_v2 (file_hash, data) VALUES (?,?)", (sha, bytes(buf)))
                    get_thumbs_db().commit()
                    print(f"  [队列] ✅ {f.name} ({len(buf)/1024/1024:.1f}MB)", flush=True)
                _time.sleep(0.5)  # 每个文件之间喘口气
        except Exception as e:
            print(f"  [队列] ⚠️  {e}", flush=True)
        _time.sleep(10)  # 每 10 秒扫描一次新文件
_t.Thread(target=_process_geom_queue, daemon=True).start()

def db_get_models(include_deleted=False):
    c = get_db().cursor()
    rows = c.execute("SELECT * FROM models ORDER BY id DESC" if include_deleted else "SELECT * FROM models WHERE deleted_at IS NULL ORDER BY id DESC").fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["tags"] = json.loads(d["tags"]) if isinstance(d["tags"], str) else d["tags"]
        d["printed"] = bool(d["printed"])
        result.append(d)
    return result

def db_get_meta():
    c = get_db().cursor()
    rows = c.execute("SELECT key, value FROM app_meta").fetchall()
    return {r["key"]: r["value"] for r in rows}

def db_set_meta(key, value):
    c = get_db().cursor()
    c.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)", (key, json.dumps(value) if not isinstance(value, str) else value))
    get_db().commit()

# ─── 3MF Geometry Extraction (server-side) ────────
def _extract_3mf_geometry(src_path):
    meshes = []
    try:
        with zipfile.ZipFile(src_path) as z:
            model_names = [n for n in z.namelist() if not n.endswith("/") and n.lower().endswith(".model")]
            all_xmls = {}
            for n in model_names:
                all_xmls[n] = z.read(n).decode("utf-8")
            all_objects = {}
            all_builds = []
            MAT_ID = [1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1]
            for xml in all_xmls.values():
                for op in re.split(r'<[^:>]*:?object\s', xml)[1:]:
                    oid_m = re.search(r'id="(\d+)"', op)
                    if not oid_m: continue
                    oid = oid_m.group(1)
                    local_mat = None
                    tm = re.search(r'transform="([^"]*)"', op)
                    if tm:
                        vals = tm.group(1).strip().split()
                        if len(vals) == 12:
                            p = [float(v) for v in vals]
                            local_mat = [p[0],p[1],p[2],0, p[3],p[4],p[5],0, p[6],p[7],p[8],0, p[9],p[10],p[11],1]
                    entry = {"localMat": local_mat, "geo": None, "components": []}
                    ms = re.search(r'<mesh>([\s\S]*?)</mesh>', op, re.I)
                    if ms:
                        verts, idx = [], []
                        for vm in re.finditer(r'<[^:>]*:?vertex[^>]*x="([^"]*)"\s+y="([^"]*)"\s+z="([^"]*)"[^>]*/?>', ms.group(1)):
                            verts.extend([float(vm.group(1)), float(vm.group(2)), float(vm.group(3))])
                        for tm2 in re.finditer(r'<[^:>]*:?triangle[^>]*v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"[^>]*/?>', ms.group(1)):
                            idx.extend([int(tm2.group(1)), int(tm2.group(2)), int(tm2.group(3))])
                        if verts and idx:
                            entry["geo"] = {"positions": verts, "indices": idx}
                    for cm in re.finditer(r'<[^:>]*:?component[^>]*objectid="(\d+)"[^>]*>', op):
                        ct = op[cm.start():cm.start()+200]
                        cm2 = re.search(r'transform="([^"]*)"', ct)
                        ct_mat = None
                        if cm2:
                            vals2 = cm2.group(1).strip().split()
                            if len(vals2) == 12:
                                p2 = [float(v) for v in vals2]
                                ct_mat = [p2[0],p2[1],p2[2],0, p2[3],p2[4],p2[5],0, p2[6],p2[7],p2[8],0, p2[9],p2[10],p2[11],1]
                        entry["components"].append({"oid": cm.group(1), "transform": ct_mat})
                    all_objects[oid] = entry
                for bim in re.finditer(r'<[^:>]*:?item[^>]*objectid="(\d+)"[^>]*>', xml):
                    bt = xml[bim.start():bim.start()+200]
                    bm2 = re.search(r'transform="([^"]*)"', bt)
                    bt_mat = None
                    if bm2:
                        vals3 = bm2.group(1).strip().split()
                        if len(vals3) == 12:
                            p3 = [float(v) for v in vals3]
                            bt_mat = [p3[0],p3[1],p3[2],0, p3[3],p3[4],p3[5],0, p3[6],p3[7],p3[8],0, p3[9],p3[10],p3[11],1]
                    all_builds.append({"oid": bim.group(1), "transform": bt_mat})
            def _cp(a): return a[:] if a else None
            def _mul(a, b):
                r = [0.0]*16
                for i in range(4):
                    for j in range(4):
                        r[j*4+i] = a[i]*b[j*4] + a[4+i]*b[j*4+1] + a[8+i]*b[j*4+2] + a[12+i]*b[j*4+3]
                for i in range(16): a[i] = r[i]
            visited = set()
            def expand(oid, pm, depth=0):
                if depth > 20 or oid in visited: return
                visited.add(oid)
                entry = all_objects.get(oid)
                if not entry: return
                c = None
                if entry["localMat"] or pm:
                    c = _cp(entry["localMat"] or MAT_ID)
                    if pm: _mul(c, pm)
                if entry["geo"]:
                    meshes.append({"positions": entry["geo"]["positions"], "indices": entry["geo"]["indices"], "transform": c or MAT_ID})
                for comp in entry["components"]:
                    ch = None
                    if comp["transform"] or c:
                        ch = _cp(comp["transform"] or MAT_ID)
                        if c: _mul(ch, c)
                    expand(comp["oid"], ch, depth+1)
            if all_builds:
                for b in all_builds:
                    visited = set()
                    expand(b["oid"], b["transform"])
            if not meshes:
                visited = set()
                for o in all_objects: expand(o, None)
    except Exception as e:
        print(f"  ERROR extracting 3MF: {e}", flush=True)
    return meshes

# ─── Request Handler ──────────────────────
class ModBoxHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    # ─── Routing ──────────────────────
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/load": self._handle_load()
        elif parsed.path == "/api/config": self._handle_config_get()
        elif parsed.path.startswith("/api/file/"): self._handle_file_get(parsed)
        elif parsed.path.startswith("/api/thumb/"): self._handle_thumb_get(parsed)
        elif parsed.path.startswith("/api/geom-bin/"): self._handle_geom_bin(parsed)
        else: super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/save": self._handle_save()
        elif parsed.path == "/api/config": self._handle_config_set()
        elif parsed.path == "/api/upload": self._handle_upload()
        elif parsed.path == "/api/export-zip": self._handle_export_zip()
        elif parsed.path == "/api/store-file": self._handle_store_file(parsed)
        elif parsed.path.startswith("/api/thumb/"): self._handle_thumb_set(parsed)
        elif parsed.path.startswith("/api/geom-bin/"): self._handle_geom_set(parsed)
        elif parsed.path == "/api/reset": self._handle_reset()
        elif parsed.path == "/send-to-slicer": self._handle_send(parsed)
        else: self.send_error(404)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/file/"): self._handle_file_del(parsed)
        else: self.send_error(404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    # ─── API helpers ──────────────
    def _json(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    # ─── API: Load full state ─────
    def _handle_load(self):
        models = db_get_models(include_deleted=True)
        trash = [m for m in models if m.get("deleted_at")]
        active = [m for m in models if not m.get("deleted_at")]
        meta = db_get_meta()
        c = get_db().cursor()
        params_rows = c.execute("SELECT * FROM print_params").fetchall()
        params = {str(r["model_id"]): {k: v for k, v in dict(r).items() if k not in ("model_id",)} for r in params_rows}
        # thumbs from thumbs_v2 (hash-addressed)
        tc = get_thumbs_db().cursor()
        thumbs = {}
        for tr in tc.execute("SELECT file_hash, data_url FROM thumbs_v2").fetchall():
            h = tr["file_hash"]
            if h.startswith("model_"):
                # Fallback: stored by model_id when file_hash wasn't available
                thumbs[h[6:]] = tr["data_url"]
            else:
                mrow = c.execute("SELECT id FROM models WHERE file_hash=?", (h,)).fetchone()
                if mrow:
                    thumbs[str(mrow["id"])] = tr["data_url"]
        adj_rows = c.execute("SELECT * FROM adjustments").fetchall()
        adjustments = {str(r["model_id"]): json.loads(r["data"]) for r in adj_rows}
        self._json(200, {"models": active, "trash": trash, "params": params, "thumbs": thumbs, "adjustments": adjustments, "meta": meta})

    # ─── API: Save full state ─────
    def _handle_save(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            c = get_db().cursor()
            all_items = (body.get("models") or []) + (body.get("trash") or [])
            c.execute("DELETE FROM models")
            for m in all_items:
                tags = json.dumps(m.get("tags", [])) if isinstance(m.get("tags"), (list, tuple, dict)) else (m.get("tags") or "[]")
                c.execute("INSERT OR REPLACE INTO models (id,title,format,size,date,tags,printed,emoji,shape,collection,folder,nas_url,deleted_at,file_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (m["id"], m.get("title",""), m.get("format",""), m.get("size",""), m.get("date",""),
                     tags, 1 if m.get("printed") else 0, m.get("emoji",""), m.get("shape","box"),
                     m.get("collection",""), m.get("folder",""), m.get("nasUrl",""), m.get("deleted_at") or m.get("deletedAt"),
                     m.get("file_hash","")))
            c.execute("DELETE FROM print_params")
            for mid, p in (body.get("params") or {}).items():
                c.execute("INSERT INTO print_params (model_id,printer,layer_height,nozzle,filament,infill,support,notes,print_time,customs) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (int(mid), p.get("printer",""), p.get("layerHeight",""), p.get("nozzle",""), p.get("filament",""), p.get("infill",""), p.get("support",""), p.get("notes",""), p.get("printTime",""), json.dumps(p.get("customs",{}))))
            # thumbs to thumbs_v2 (hash-addressed)
            for mid, url in (body.get("thumbs") or {}).items():
                mrow2 = c.execute("SELECT file_hash FROM models WHERE id=?", (int(mid),)).fetchone()
                if mrow2 and mrow2["file_hash"]:
                    tc = get_thumbs_db().cursor()
                    tc.execute("INSERT OR REPLACE INTO thumbs_v2 (file_hash, data_url) VALUES (?,?)",
                              (mrow2["file_hash"], url))
            get_thumbs_db().commit()
            c.execute("DELETE FROM adjustments")
            for mid, data in (body.get("adjustments") or {}).items():
                c.execute("INSERT INTO adjustments (model_id, data) VALUES (?,?)", (int(mid), json.dumps(data)))
            for k, v in (body.get("meta") or {}).items():
                c.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES (?,?)", (k, str(v) if not isinstance(v, str) else v))
            get_db().commit()
            self._json(200, {"ok": True})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    # ─── File handlers ─────────────
    def _handle_file_get(self, parsed):
        """GET /api/file/{id} -- serve by hash lookup"""
        fid = parsed.path.replace("/api/file/", "")
        if not fid or "/" in fid: self._json(400, {"ok": False, "error": "invalid id"}); return
        try:
            c = get_db().cursor()
            row = c.execute("SELECT m.file_hash, m.title, f.format as f_fmt FROM models m LEFT JOIN files f ON m.file_hash=f.hash WHERE m.id=?", (int(fid),)).fetchone()
            if not row or not row["file_hash"]:
                self._json(404, {"ok": False, "error": "model not found"}); return
            h = row["file_hash"]
            ext = row["f_fmt"] or ""
            if not ext:
                for ff in (DATA_DIR/"files").iterdir():
                    if ff.stem == h: ext = ff.suffix.lstrip("."); break
                if not ext: ext = "stl"
            src = DATA_DIR / "files" / f"{h}.{ext}"
            if not src.exists():
                self._json(404, {"ok": False, "error": "file missing on disk"}); return
            ctype = {"stl":"application/sla","3mf":"application/vnd.ms-package.3dmanufacturing-tuple","obj":"text/plain"}.get(ext, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{row["title"] if row["title"] else h}.{ext}"')
            self.send_header("Content-Length", str(src.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(src, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk: break
                    self.wfile.write(chunk)
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    def _handle_file_del(self, parsed):
        fid = parsed.path.replace("/api/file/", "")
        if not fid or "/" in fid: self._json(400, {"ok": False, "error": "invalid id"}); return
        try:
            c = get_db().cursor()
            row = c.execute("SELECT file_hash FROM models WHERE id=?", (int(fid),)).fetchone()
            if row and row["file_hash"]:
                src = DATA_DIR / "files"
                for f in src.iterdir():
                    if f.stem == row["file_hash"] and f.is_file():
                        f.unlink(); break
            self._json(200, {"ok": True})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    # ─── New upload endpoint (content-addressed) ─────
    def _handle_upload(self):
        """POST /api/upload — raw body + query params: title, format, tags, emoji, shape"""
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            clen = int(self.headers.get("Content-Length", 0))
            if clen == 0: self._json(400, {"ok": False, "error": "empty body"}); return
            raw = self.rfile.read(clen)
            fname = (qs.get("name", ["model.stl"])[0] or "").strip() or "model.stl"
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "stl"
            sha = hashlib.sha256(raw).hexdigest()
            files_dir = DATA_DIR / "files"
            files_dir.mkdir(parents=True, exist_ok=True)
            dest = files_dir / f"{sha}.{ext}"
            if not dest.exists():
                dest.write_bytes(raw)
            c = get_db().cursor()
            c.execute("INSERT OR IGNORE INTO files (hash, format, size) VALUES (?,?,?)",
                      (sha, ext, len(raw)))
            title = (qs.get("title", [fname.rsplit(".", 1)[0]])[0] or "").strip() or "untitled"
            tags_str = qs.get("tags", ["[]"])[0] or "[]"
            emoji = qs.get("emoji", [chr(0x1f9ca) if ext == "3mf" else chr(0x1f4d0)])[0]
            shape_val = qs.get("shape", ["box" if ext == "3mf" else "gear"])[0]
            size_str = f"{len(raw)/1048576:.1f} MB"
            c.execute("""INSERT INTO models (title,format,size,date,tags,printed,emoji,shape,collection,folder,file_hash) VALUES (?,?,?,?,?,0,?,?,'','',?)""",
                      (title, ext, size_str, qs.get("date", [""])[0] or "", tags_str, emoji, shape_val, sha))
            mid = c.lastrowid
            get_db().commit()
            print(f"  UPLOADED: id={mid} title={title} hash={sha[:12]} size={size_str}", flush=True)
            # Async 3MF geometry cache (non-blocking, Worker fallback handles interim opens)
            if ext == "3mf" and dest.exists():
                def _cache_geom():
                    try:
                        meshes = _extract_3mf_geometry(dest)
                        if meshes:
                            import struct as _s
                            buf = bytearray()
                            buf += _s.pack("<I", len(meshes))
                            for m in meshes:
                                pos = m["positions"]; idx = m["indices"]; tf = m.get("transform")
                                buf += _s.pack("<I", len(pos)//3)
                                buf += _s.pack(f"<{len(pos)}f", *pos)
                                buf += _s.pack("<I", len(idx))
                                if idx: buf += _s.pack(f"<{len(idx)}I", *idx)
                                buf += _s.pack("<B", 1 if tf else 0) + _s.pack("<BBB", 0, 0, 0)
                                if tf: buf += _s.pack(f"<{len(tf)}f", *tf)
                            c2 = get_thumbs_db().cursor()
                            c2.execute("INSERT OR REPLACE INTO geom_v2 (file_hash, data) VALUES (?,?)", (sha, bytes(buf)))
                            get_thumbs_db().commit()
                            print(f"  GEOM CACHED: id={mid} ({len(buf)/1024/1024:.1f}MB)", flush=True)
                    except Exception as e:
                        print(f"  GEOM FAILED {mid}: {e}", flush=True)
                threading.Thread(target=_cache_geom, daemon=True).start()
            self._json(200, {"ok": True, "id": mid, "hash": sha})
        except Exception as e:
            import traceback; traceback.print_exc()
            self._json(500, {"ok": False, "error": str(e)})

    def _handle_store_file(self, parsed):
        """POST /api/store-file -- legacy endpoint, uses hash storage"""
        try:
            qs = urllib.parse.parse_qs(parsed.query)
            fid = (qs.get("id", [""])[0] or "").strip()
            fname = (qs.get("name", ["model.stl"])[0] or "").strip()
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "bin"
            if not fid: self._json(400, {"ok": False, "error": "missing id"}); return
            clen = int(self.headers.get("Content-Length", 0))
            if clen == 0: self._json(400, {"ok": False, "error": "empty file"}); return
            data = bytearray()
            while len(data) < clen:
                chunk = self.rfile.read(min(65536, clen - len(data)))
                if not chunk: break
                data.extend(chunk)
            sha = hashlib.sha256(data).hexdigest()
            ext_clean = ext.lstrip(".")
            dest = DATA_DIR / "files" / f"{sha}.{ext_clean}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                dest.write_bytes(bytes(data))
            c = get_db().cursor()
            c.execute("INSERT OR IGNORE INTO files (hash, format, size) VALUES (?,?,?)",
                      (sha, ext_clean, len(data)))
            c.execute("UPDATE models SET file_hash=? WHERE id=?", (sha, int(fid)))
            get_db().commit()
            if ext == "3mf":
                def _cache():
                    try:
                        meshes = _extract_3mf_geometry(dest)
                        if meshes:
                            import struct as _s
                            buf = bytearray()
                            buf += _s.pack("<I", len(meshes))
                            for m in meshes:
                                pos = m["positions"]; idx = m["indices"]; tf = m.get("transform")
                                buf += _s.pack("<I", len(pos)//3)
                                buf += _s.pack(f"<{len(pos)}f", *pos)
                                buf += _s.pack("<I", len(idx))
                                if idx: buf += _s.pack(f"<{len(idx)}I", *idx)
                                buf += _s.pack("<B", 1 if tf else 0) + _s.pack("<BBB", 0, 0, 0)
                                if tf: buf += _s.pack(f"<{len(tf)}f", *tf)
                            sha_h = sha  # use the already-computed hash
                            c2 = get_thumbs_db().cursor()
                            c2.execute("INSERT OR REPLACE INTO geom_v2 (file_hash, data) VALUES (?,?)", (sha_h, bytes(buf)))
                            get_thumbs_db().commit()
                            print(f"  GEOM CACHED: {fid} ({len(buf)/1024/1024:.1f}MB)", flush=True)
                    except Exception as e:
                        print(f"  GEOM FAILED {fid}: {e}", flush=True)
                threading.Thread(target=_cache, daemon=True).start()
            self._json(200, {"ok": True, "size": len(data)})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    # ─── Thumbnail handlers ────────
    def _handle_thumb_get(self, parsed):
        mid = parsed.path.replace("/api/thumb/", "")
        if not mid or "/" in mid: self._json(400, {"ok": False, "error": "invalid id"}); return
        c = get_db().cursor()
        mrow = c.execute("SELECT file_hash FROM models WHERE id=?", (int(mid),)).fetchone()
        if not mrow or not mrow["file_hash"]:
            self._json(404, {"ok": False, "error": "model not found"}); return
        tc = get_thumbs_db().cursor()
        row = tc.execute("SELECT data_url FROM thumbs_v2 WHERE file_hash=?", (mrow["file_hash"],)).fetchone()
        if row: self._json(200, {"data_url": row["data_url"]})
        else: self._json(404, {"ok": False, "error": "not cached"})

    def _handle_thumb_set(self, parsed):
        mid = parsed.path.replace("/api/thumb/", "")
        if not mid or "/" in mid: self._json(400, {"ok": False, "error": "invalid id"}); return
        try:
            clen = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(clen)
            if not raw: self._json(400, {"ok": False, "error": "empty body"}); return
            body = json.loads(raw)
            data_url = body.get("data_url", "")
            if not data_url or len(data_url) < 50: self._json(400, {"ok": False, "error": "invalid data_url"}); return
            c = get_db().cursor()
            mrow = c.execute("SELECT file_hash FROM models WHERE id=?", (int(mid),)).fetchone()
            key = mrow["file_hash"] if (mrow and mrow["file_hash"]) else f"model_{mid}"
            tc = get_thumbs_db().cursor()
            tc.execute("INSERT OR REPLACE INTO thumbs_v2 (file_hash, data_url) VALUES (?,?)",
                      (key, data_url))
            get_thumbs_db().commit()
            self._json(200, {"ok": True})
        except Exception as e:
            print(f"  ERROR save thumb {mid}: {e}", flush=True)
            self._json(500, {"ok": False, "error": str(e)})

    # ─── Geometry binary cache ──────
    def _handle_geom_bin(self, parsed):
        """GET /api/geom-bin/{id} — return geometry cache by hash lookup"""
        mid = parsed.path.replace("/api/geom-bin/", "")
        if not mid or "/" in mid: self._json(400, {"ok": False, "error": "invalid id"}); return
        print(f"  [geom-bin] request for id={mid}", flush=True)
        try:
            c = get_db().cursor()
            mrow = c.execute("SELECT file_hash FROM models WHERE id=?", (int(mid),)).fetchone()
            if not mrow or not mrow["file_hash"]:
                print(f"  [geom-bin] model {mid} not found or no file_hash", flush=True)
                self._json(404, {"ok": False, "error": "model not found"}); return
            print(f"  [geom-bin] model {mid} file_hash={mrow['file_hash'][:16]}...", flush=True)
            tc = get_thumbs_db().cursor()
            row = tc.execute("SELECT data FROM geom_v2 WHERE file_hash=?", (mrow["file_hash"],)).fetchone()
            if not row:
                print(f"  [geom-bin] geom_v2 entry not found for hash {mrow['file_hash'][:16]}...", flush=True)
                self._json(404, {"ok": False, "error": "not cached"}); return
            raw = row["data"]
            print(f"  [geom-bin] returning {len(raw)} bytes", flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw.encode("latin-1") if isinstance(raw, str) else raw)
        except Exception as e:
            print(f"  [geom-bin] ERROR: {e}", flush=True)
            import traceback; traceback.print_exc()
            self._json(500, {"ok": False, "error": str(e)})

    def _handle_geom_set(self, parsed):
        """POST /api/geom-bin/{id} — store geometry binary (reserved)"""
        self._json(200, {"ok": True})

    # ─── Reset ─────────────────────
    def _handle_reset(self):
        try:
            c = get_db().cursor()
            c.executescript("DELETE FROM models; DELETE FROM files; DELETE FROM print_params; DELETE FROM adjustments; DELETE FROM app_meta;")
            get_db().commit()
            tc = get_thumbs_db().cursor()
            tc.executescript("DELETE FROM thumbs; DELETE FROM geom; DELETE FROM thumbs_v2; DELETE FROM geom_v2;")
            get_thumbs_db().commit()
            for f in DATA_DIR.iterdir():
                if f.is_file(): f.unlink()
            files_dir = DATA_DIR / "files"
            if files_dir.exists():
                for f in files_dir.iterdir():
                    if f.is_file(): f.unlink()
            self._json(200, {"ok": True, "message": "All data cleared"})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    # ─── Config ────────────────────
    def _handle_config_get(self):
        self._json(200, {"data_dir": str(DATA_DIR), "db_path": str(DB_PATH), "thumbs_db_path": str(THUMBS_DB_PATH)})

    def _handle_config_set(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            new_path = Path(body.get("data_dir", str(DATA_DIR)))
            cfg = {"data_dir": str(new_path)}
            CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
            self._json(200, {"ok": True, "data_dir": str(new_path), "note": "请重启服务器使设置生效"})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    # ─── Export ZIP ────────────────
    def _handle_export_zip(self):
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len == 0: self._json(400, {"ok": False, "error": "empty"}); return
        downloads = os.path.join(os.path.expanduser("~"), "Downloads")
        os.makedirs(downloads, exist_ok=True)
        try:
            body = self.rfile.read(content_len)
            ts = time.strftime("%Y%m%d_%H%M%S")
            path = os.path.join(downloads, f"ModBox_backup_{ts}.zip")
            with open(path, "wb") as f: f.write(body)
            self._json(200, {"ok": True, "path": path})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

    # ─── Send to slicer ────────────
    def _handle_send(self, parsed):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            model_id = body.get("id", ""); slicer = body.get("slicer", "orcaslicer")
            src = None
            for f in DATA_DIR.iterdir():
                if f.stem == str(model_id) and f.suffix.lower() in (".stl", ".3mf", ".obj"):
                    src = f; break
            if not src: self._json(404, {"ok": False, "error": f"model {model_id} not found"}); return
            app_path = SLICER_PATHS.get(slicer)
            if not app_path: self._json(400, {"ok": False, "error": f"unknown slicer: {slicer}"}); return
            subprocess.Popen(["open", "-a", app_path, str(src)])
            self._json(200, {"ok": True, "message": f"已发送到 {slicer}"})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})

if __name__ == "__main__":
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), ModBoxHandler)
    print(f"\n{'═'*45}")
    print(f"  🖨️  ModBox v1.0")
    print(f"  🌐  http://localhost:{PORT}")
    print(f"  📦  DB: {DB_PATH}")
    print(f"  📁  Files: {DATA_DIR}")
    print(f"{'═'*45}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 服务已关闭")
        server.server_close()
