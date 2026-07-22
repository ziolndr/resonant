#!/usr/bin/env python3
from __future__ import annotations

from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
import argparse
import contextlib
import gzip
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import threading
import time
from typing import Any

import numpy as np

DIM = 72
DTYPE = "<f4"

def utc_now() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).isoformat()

def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()

def atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)

class DirectoryLock:
    def __init__(self, path: Path):
        self.path = path
        self.owned = False
    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.mkdir()
            self.owned = True
        except FileExistsError:
            self.owned = False
        return self
    def __exit__(self, exc_type, exc, tb):
        if self.owned:
            with contextlib.suppress(Exception):
                self.path.rmdir()

class VerticalIndex:
    def __init__(self, field_root: Path, live_root: Path, slug: str):
        self.field_root = field_root
        self.live_root = live_root
        self.slug = slug
        self.db_path = live_root / "metadata.sqlite3"
        self.vectors_path = live_root / "vectors.f32"
        self.norms_path = live_root / "norms.f32"
        self.state_path = live_root / "state.json"
        self.lock_path = live_root / ".sync.lock"
        self._mutex = threading.RLock()
        self._vectors = None
        self._norms = None
        self._count = 0
        self._version = 0
        live_root.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._repair_alignment()
        self.reload()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=60)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=MEMORY")
        return connection

    def _init_db(self) -> None:
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS items (
                    row_id INTEGER PRIMARY KEY,
                    source TEXT NOT NULL,
                    source_id TEXT,
                    type TEXT,
                    title TEXT NOT NULL,
                    year TEXT,
                    external_url TEXT,
                    publisher TEXT,
                    overview TEXT,
                    image_url TEXT,
                    raw_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_items_source ON items(source);
                CREATE INDEX IF NOT EXISTS idx_items_type ON items(type);
                CREATE TABLE IF NOT EXISTS indexed_shards (
                    manifest_path TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    start_row INTEGER NOT NULL,
                    created_at TEXT,
                    metadata_sha256 TEXT,
                    vectors_sha256 TEXT,
                    norms_sha256 TEXT,
                    indexed_at TEXT NOT NULL
                );
            """)

    def _db_count(self) -> int:
        with self.connect() as db:
            row = db.execute("SELECT COALESCE(MAX(row_id) + 1, 0) AS n FROM items").fetchone()
            return int(row["n"])

    def _repair_alignment(self) -> None:
        count = self._db_count()
        expected_vectors = count * DIM * 4
        expected_norms = count * 4
        for path, expected in ((self.vectors_path, expected_vectors), (self.norms_path, expected_norms)):
            if not path.exists():
                path.touch()
            actual = path.stat().st_size
            if actual < expected:
                raise RuntimeError(f"{self.slug}: {path.name} is shorter than SQLite state: {actual} < {expected}")
            if actual > expected:
                with path.open("r+b") as handle:
                    handle.truncate(expected)

    def manifests(self) -> list[Path]:
        root = self.field_root / "shards"
        if not root.exists():
            return []
        return sorted(
            p for p in root.glob("*/shard-*/manifest.json")
            if p.is_file() and ".tmp" not in p.parent.name
        )

    def _validate_manifest(self, path: Path) -> tuple[dict[str, Any], Path, Path, Path]:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        count = int(manifest.get("count") or 0)
        dim = int(manifest.get("dim") or DIM)
        if count <= 0:
            raise RuntimeError(f"{path}: count must be positive")
        if dim != DIM:
            raise RuntimeError(f"{path}: dimension {dim} != {DIM}")
        if not bool(manifest.get("use_freq", True)):
            raise RuntimeError(f"{path}: use_freq must be true")
        base = path.parent
        metadata = base / (manifest.get("metadata_file") or "metadata.jsonl.gz")
        vectors = base / (manifest.get("vectors_file") or "vectors.f32")
        norms = base / (manifest.get("norms_file") or "norms.f32")
        for item in (metadata, vectors, norms):
            if not item.is_file():
                raise RuntimeError(f"{path}: missing {item.name}")
        if vectors.stat().st_size != count * DIM * 4:
            raise RuntimeError(f"{path}: vectors byte mismatch")
        if norms.stat().st_size != count * 4:
            raise RuntimeError(f"{path}: norms byte mismatch")
        return manifest, metadata, vectors, norms

    @staticmethod
    def _record_fields(record: dict[str, Any], source: str) -> tuple[Any, ...]:
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        title = str(record.get("title") or metadata.get("title") or record.get("source_id") or "Untitled")
        image = (
            record.get("image_url")
            or record.get("imageUrl")
            or record.get("poster")
            or record.get("posterPath")
            or metadata.get("image_url")
            or metadata.get("imageUrl")
            or metadata.get("image")
            or metadata.get("poster")
            or metadata.get("posterPath")
        )
        overview = (
            record.get("overview")
            or record.get("description")
            or metadata.get("overview")
            or metadata.get("description")
            or record.get("candidate_text")
            or ""
        )
        return (
            source,
            str(record.get("source_id") or record.get("id") or ""),
            str(record.get("type") or record.get("record_type") or metadata.get("type") or "item"),
            title,
            str(record.get("year") or metadata.get("year") or ""),
            str(record.get("external_url") or record.get("url") or metadata.get("external_url") or metadata.get("url") or ""),
            str(record.get("publisher") or metadata.get("publisher") or ""),
            str(overview),
            str(image or ""),
            json.dumps(record, ensure_ascii=False, separators=(",", ":")),
        )

    def sync(self, max_new: int = 0) -> dict[str, Any]:
        with DirectoryLock(self.lock_path) as lock:
            if not lock.owned:
                return {"ok": True, "busy": True, "count": self._count}
            self._repair_alignment()
            with self.connect() as db:
                indexed = {r[0] for r in db.execute("SELECT manifest_path FROM indexed_shards")}
            pending = [p for p in self.manifests() if str(p.resolve()) not in indexed]
            if max_new > 0:
                pending = pending[:max_new]
            added_rows = 0
            added_shards = 0
            for manifest_path in pending:
                manifest, metadata_path, vectors_path, norms_path = self._validate_manifest(manifest_path)
                source = str(manifest.get("source") or manifest_path.parent.parent.name)
                count = int(manifest["count"])
                start_row = self._db_count()
                before_v = self.vectors_path.stat().st_size
                before_n = self.norms_path.stat().st_size
                try:
                    with self.vectors_path.open("ab") as out_v, vectors_path.open("rb") as in_v:
                        shutil.copyfileobj(in_v, out_v, length=8 * 1024 * 1024)
                    with self.norms_path.open("ab") as out_n, norms_path.open("rb") as in_n:
                        shutil.copyfileobj(in_n, out_n, length=8 * 1024 * 1024)
                    rows: list[tuple[Any, ...]] = []
                    seen = 0
                    opener = gzip.open if metadata_path.suffix == ".gz" else open
                    with opener(metadata_path, "rt", encoding="utf-8", errors="replace") as handle:
                        for line in handle:
                            if not line.strip():
                                continue
                            record = json.loads(line)
                            rows.append((start_row + seen, *self._record_fields(record, source)))
                            seen += 1
                            if len(rows) >= 5000:
                                with self.connect() as db:
                                    db.executemany(
                                        "INSERT INTO items(row_id,source,source_id,type,title,year,external_url,publisher,overview,image_url,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                        rows,
                                    )
                                rows.clear()
                    if rows:
                        with self.connect() as db:
                            db.executemany(
                                "INSERT INTO items(row_id,source,source_id,type,title,year,external_url,publisher,overview,image_url,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                rows,
                            )
                    if seen != count:
                        raise RuntimeError(f"{manifest_path}: metadata rows {seen} != manifest count {count}")
                    with self.connect() as db:
                        db.execute(
                            "INSERT INTO indexed_shards(manifest_path,source,count,start_row,created_at,metadata_sha256,vectors_sha256,norms_sha256,indexed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                            (
                                str(manifest_path.resolve()), source, count, start_row,
                                str(manifest.get("created_at") or ""),
                                str(manifest.get("metadata_sha256") or ""),
                                str(manifest.get("vectors_sha256") or ""),
                                str(manifest.get("norms_sha256") or ""),
                                utc_now(),
                            ),
                        )
                    added_rows += count
                    added_shards += 1
                except Exception:
                    with self.vectors_path.open("r+b") as handle:
                        handle.truncate(before_v)
                    with self.norms_path.open("r+b") as handle:
                        handle.truncate(before_n)
                    with self.connect() as db:
                        db.execute("DELETE FROM items WHERE row_id >= ?", (start_row,))
                        db.execute("DELETE FROM indexed_shards WHERE manifest_path = ?", (str(manifest_path.resolve()),))
                    raise
            if added_shards:
                self.reload()
            self.write_state()
            return {"ok": True, "added_shards": added_shards, "added_rows": added_rows, "count": self._count}

    def write_state(self) -> None:
        with self.connect() as db:
            source_rows = db.execute("SELECT source, COUNT(*) AS n FROM items GROUP BY source ORDER BY source").fetchall()
            shard_count = int(db.execute("SELECT COUNT(*) FROM indexed_shards").fetchone()[0])
        atomic_json(self.state_path, {
            "schema_version": 1,
            "vertical": self.slug,
            "count": self._count,
            "dim": DIM,
            "use_freq": True,
            "shards": shard_count,
            "sources": {str(r["source"]): int(r["n"]) for r in source_rows},
            "updated_at": utc_now(),
        })

    def reload(self) -> None:
        with self._mutex:
            count = self._db_count()
            self._repair_alignment()
            self._vectors = (
                np.memmap(self.vectors_path, dtype=DTYPE, mode="r", shape=(count, DIM))
                if count else None
            )
            self._norms = (
                np.memmap(self.norms_path, dtype=DTYPE, mode="r", shape=(count,))
                if count else None
            )
            self._count = count
            self._version += 1

    @property
    def count(self) -> int:
        return self._count

    def manifest(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                state = json.loads(self.state_path.read_text())
            except Exception:
                state = {}
        else:
            state = {}
        state.update({
            "ok": True,
            "vertical": self.slug,
            "count": self._count,
            "dim": DIM,
            "use_freq": True,
            "index": "immutable-shard-exact-scan",
            "field_root": str(self.field_root),
        })
        return state

    def search(self, query_vector: np.ndarray, k: int, offset: int) -> list[dict[str, Any]]:
        with self._mutex:
            count = self._count
            vectors = self._vectors
            norms = self._norms
            version = self._version
        if count <= 0 or vectors is None or norms is None:
            return []
        q = np.asarray(query_vector, dtype=np.float32).reshape(-1)
        if q.shape[0] != DIM:
            raise ValueError(f"query dimension {q.shape[0]} != {DIM}")
        qnorm = float(np.linalg.norm(q))
        if not math.isfinite(qnorm) or qnorm <= 0:
            raise ValueError("query norm is zero or invalid")
        target = min(count, max(1, int(k) + int(offset)))
        candidate_ids: list[np.ndarray] = []
        candidate_scores: list[np.ndarray] = []
        chunk_rows = 100_000
        for start in range(0, count, chunk_rows):
            end = min(count, start + chunk_rows)
            block = np.asarray(vectors[start:end], dtype=np.float32)
            block_norms = np.asarray(norms[start:end], dtype=np.float32)
            denom = block_norms * qnorm
            raw = block @ q
            scores = np.divide(raw, denom, out=np.full_like(raw, -np.inf), where=denom > 0)
            local_n = min(target, scores.shape[0])
            if local_n == scores.shape[0]:
                idx = np.arange(scores.shape[0], dtype=np.int64)
            else:
                idx = np.argpartition(scores, -local_n)[-local_n:]
            candidate_ids.append(idx + start)
            candidate_scores.append(scores[idx])
        ids = np.concatenate(candidate_ids)
        scores = np.concatenate(candidate_scores)
        if ids.shape[0] > target:
            keep = np.argpartition(scores, -target)[-target:]
            ids = ids[keep]
            scores = scores[keep]
        order = np.argsort(scores)[::-1]
        ids = ids[order]
        scores = scores[order]
        selected_ids = [int(v) for v in ids[offset:offset + k]]
        selected_scores = [float(v) for v in scores[offset:offset + k]]
        if not selected_ids:
            return []
        placeholders = ",".join("?" for _ in selected_ids)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM items WHERE row_id IN ({placeholders})",
                selected_ids,
            ).fetchall()
        by_id = {int(row["row_id"]): row for row in rows}
        results = []
        for rank, (row_id, score) in enumerate(zip(selected_ids, selected_scores), start=offset + 1):
            row = by_id.get(row_id)
            if row is None:
                continue
            try:
                raw = json.loads(row["raw_json"])
            except Exception:
                raw = {}
            metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            result = dict(metadata)
            result.update({
                "source": row["source"],
                "source_id": row["source_id"],
                "type": row["type"],
                "title": row["title"],
                "year": row["year"],
                "external_url": row["external_url"],
                "publisher": row["publisher"],
                "overview": row["overview"],
                "imageUrl": row["image_url"],
                "rank": rank,
                "score": score,
                "resonance": score,
                "vertical": self.slug,
            })
            results.append({k: v for k, v in result.items() if v not in (None, "")})
        if version != self._version:
            return self.search(query_vector, k, offset)
        return results

def embed_text(text: str, primary: str, fallback: str | None, timeout: int = 120) -> np.ndarray:
    payload = json.dumps({"texts": [text], "use_freq": True}).encode()
    last_error: Exception | None = None
    for endpoint in [primary, fallback]:
        if not endpoint:
            continue
        request = Request(endpoint, data=payload, headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
        try:
            with urlopen(request, timeout=timeout) as response:
                data = json.load(response)
            vectors = data.get("vectors") or data.get("embeddings")
            if not isinstance(vectors, list) or len(vectors) != 1:
                raise RuntimeError(f"invalid embedding response from {endpoint}")
            vector = np.asarray(vectors[0], dtype=np.float32)
            if vector.shape != (DIM,):
                raise RuntimeError(f"embedding dimension from {endpoint} is {vector.shape}")
            return vector
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"all embedding endpoints failed: {last_error!r}")

def proxy_json(upstream: str, method: str, route: str, body: bytes | None = None) -> tuple[int, bytes]:
    url = upstream.rstrip("/") + route
    req = Request(url, data=body, method=method, headers={"Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=240) as response:
            return int(response.status), response.read()
    except HTTPError as exc:
        return int(exc.code), exc.read()

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--slug", required=True)
    parser.add_argument("--field-root", required=True)
    parser.add_argument("--live-root", required=True)
    parser.add_argument("--assets-root", required=True)
    parser.add_argument("--html", default="index.html")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--embed-primary", default="http://127.0.0.1:8000/v1/embed")
    parser.add_argument("--embed-fallback", default="https://api.arbiter.traut.ai/public/embed")
    parser.add_argument("--sync-interval", type=int, default=20)
    parser.add_argument("--upstream")
    parser.add_argument("--sync-only", action="store_true")
    args = parser.parse_args()

    field_root = Path(args.field_root).expanduser().resolve()
    live_root = Path(args.live_root).expanduser().resolve()
    assets_root = Path(args.assets_root).expanduser().resolve()
    assets_root.mkdir(parents=True, exist_ok=True)

    if args.upstream:
        index = None
    else:
        index = VerticalIndex(field_root, live_root, args.slug)
        if args.sync_only:
            print(json.dumps(index.sync(), indent=2))
            return

        def sync_loop() -> None:
            while True:
                try:
                    result = index.sync()
                    if result.get("added_shards"):
                        print(f"[{args.slug}] indexed {result['added_shards']} shard(s), {result['added_rows']:,} rows", flush=True)
                except Exception as exc:
                    print(f"[{args.slug}] sync failed: {exc!r}", file=sys.stderr, flush=True)
                time.sleep(max(5, args.sync_interval))
        threading.Thread(target=sync_loop, daemon=True).start()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(assets_root), **kw)

        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def send_json(self, status: int, payload: Any):
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            route = self.path.split("?", 1)[0]
            if route in {"/field/health", "/field/v1/manifest", "/api/health", "/api/manifest"}:
                if args.upstream:
                    status, raw = proxy_json(args.upstream, "GET", "/field/v1/manifest")
                    try:
                        payload = json.loads(raw)
                    except Exception:
                        payload = {"ok": status < 400, "upstream": args.upstream, "raw": raw.decode(errors="replace")}
                    payload["vertical"] = args.slug
                    payload["upstream"] = args.upstream
                    self.send_json(status, payload)
                else:
                    self.send_json(200, index.manifest())
                return
            if route == "/" and args.html != "index.html":
                self.path = "/" + args.html
            super().do_GET()

        def do_POST(self):
            route = self.path.split("?", 1)[0]
            if route not in {"/field/v1/search", "/api/search"}:
                self.send_json(404, {"error": "not found"})
                return
            size = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(size)
            if args.upstream:
                status, raw = proxy_json(args.upstream, "POST", "/field/v1/search", body)
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {"error": raw.decode(errors="replace")}
                payload["vertical"] = args.slug
                payload["upstream"] = args.upstream
                self.send_json(status, payload)
                return
            try:
                request = json.loads(body or b"{}")
                text = str(request.get("text") or request.get("query") or request.get("q") or "").strip()
                if not text:
                    raise ValueError("text is required")
                k = max(1, min(250, int(request.get("k") or request.get("limit") or 24)))
                offset = max(0, min(10000, int(request.get("offset") or 0)))
                started = time.perf_counter()
                vector = embed_text(text, args.embed_primary, args.embed_fallback)
                results = index.search(vector, k, offset)
                elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
                self.send_json(200, {
                    "ok": True,
                    "query": text,
                    "vertical": args.slug,
                    "count": index.count,
                    "field_count": index.count,
                    "elapsed_ms": elapsed_ms,
                    "results": results,
                })
            except Exception as exc:
                self.send_json(500, {"error": "vertical search failed", "detail": repr(exc), "vertical": args.slug})

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"{args.slug.upper()} field server · http://{args.host}:{args.port} · field={field_root}", flush=True)
    server.serve_forever()

if __name__ == "__main__":
    main()
