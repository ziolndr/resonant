#!/usr/bin/env python3
from __future__ import annotations

from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
import argparse
import json
import os

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "vertical.json").read_text())
BACKEND = os.environ.get(
    "SUMMON_BACKEND_URL",
    "http://127.0.0.1:8787",
).rstrip("/")

TYPES = {
    str(value).strip().lower()
    for value in CONFIG.get("types", [])
}
SOURCES = [
    str(value).strip().lower()
    for value in CONFIG.get("sources", [])
]

def clean(value: object) -> str:
    return str(value or "").strip().lower()

def matches(row: dict) -> bool:
    kind = clean(
        row.get("type")
        or row.get("object_type")
        or row.get("format")
        or row.get("record_type")
        or (row.get("metadata") or {}).get("type")
    )
    source = clean(
        row.get("source")
        or row.get("provider")
        or row.get("source_name")
        or (row.get("metadata") or {}).get("source")
    )

    if kind in TYPES:
        return True

    return any(
        wanted == source or wanted in source
        for wanted in SOURCES
    )

def universal_search(
    text: str,
    limit: int,
    offset: int,
) -> dict:
    output: list[dict] = []
    raw_offset = 0
    field_count = 0
    elapsed_ms = 0.0

    skipped = 0

    for _ in range(14):
        payload = json.dumps(
            {
                "text": text,
                "k": 200,
                "offset": raw_offset,
            }
        ).encode()

        request = Request(
            f"{BACKEND}/field/v1/search",
            data=payload,
            headers={
                "content-type": "application/json",
                "accept": "application/json",
            },
            method="POST",
        )

        with urlopen(request, timeout=180) as response:
            data = json.load(response)

        rows = (
            data.get("results")
            or data.get("matches")
            or data.get("items")
            or []
        )

        field_count = int(
            data.get("field_count")
            or field_count
            or 0
        )
        elapsed_ms += float(
            data.get("elapsed_ms")
            or 0
        )

        if not rows:
            break

        for row in rows:
            if not isinstance(row, dict) or not matches(row):
                continue

            if skipped < offset:
                skipped += 1
                continue

            output.append(row)

            if len(output) >= limit:
                break

        if len(output) >= limit or len(rows) < 200:
            break

        raw_offset += len(rows)

    return {
        "query": text,
        "vertical": CONFIG["slug"],
        "product": CONFIG["name"],
        "count": len(output),
        "field_count": field_count,
        "elapsed_ms": elapsed_ms,
        "results": output,
    }

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            directory=str(ROOT),
            **kwargs,
        )

    def send_json(self, status: int, payload: object) -> None:
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()

        self.send_response(status)
        self.send_header(
            "content-type",
            "application/json; charset=utf-8",
        )
        self.send_header(
            "content-length",
            str(len(raw)),
        )
        self.send_header(
            "cache-control",
            "no-store",
        )
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]

        if route in {
            "/api/manifest",
            "/field/v1/manifest",
            "/api/health",
        }:
            try:
                with urlopen(
                    f"{BACKEND}/field/v1/manifest",
                    timeout=20,
                ) as response:
                    universal = json.load(response)

                self.send_json(
                    200,
                    {
                        "ok": True,
                        "vertical": CONFIG["slug"],
                        "product": CONFIG["name"],
                        "domain": CONFIG["domain"],
                        "renderer": CONFIG["renderer"],
                        "types": CONFIG["types"],
                        "source_names": CONFIG["sources"],
                        "universal_count": int(
                            universal.get("count")
                            or 0
                        ),
                        "universal_units": int(
                            universal.get("units")
                            or 0
                        ),
                        "dimensions": int(
                            universal.get("dim")
                            or 72
                        ),
                    },
                )
            except Exception as error:
                self.send_json(
                    502,
                    {
                        "error": "manifest unavailable",
                        "detail": repr(error),
                    },
                )
            return

        super().do_GET()

    def do_POST(self) -> None:
        route = self.path.split("?", 1)[0]

        if route not in {
            "/api/search",
            "/field/v1/search",
        }:
            self.send_json(
                404,
                {"error": "not found"},
            )
            return

        try:
            size = int(
                self.headers.get("content-length")
                or 0
            )
            payload = json.loads(
                self.rfile.read(size)
            )
            text = str(
                payload.get("text")
                or payload.get("query")
                or payload.get("q")
                or ""
            ).strip()

            if not text:
                raise ValueError(
                    "text is required"
                )

            limit = max(
                1,
                min(
                    100,
                    int(
                        payload.get("k")
                        or payload.get("limit")
                        or 24
                    ),
                ),
            )

            offset = max(
                0,
                int(payload.get("offset") or 0),
            )

            self.send_json(
                200,
                universal_search(
                    text,
                    limit,
                    offset,
                ),
            )
        except Exception as error:
            self.send_json(
                500,
                {
                    "error": "vertical search failed",
                    "detail": repr(error),
                },
            )

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--port",
        type=int,
        default=8810,
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
    )
    args = parser.parse_args()

    server = ThreadingHTTPServer(
        (args.host, args.port),
        Handler,
    )

    print(
        f"{CONFIG['name']} · "
        f"http://{args.host}:{args.port} · "
        f"backend {BACKEND}",
        flush=True,
    )

    server.serve_forever()

if __name__ == "__main__":
    main()
