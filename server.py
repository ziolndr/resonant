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
UPSTREAM = os.environ.get(
    "RESONANT_FIELD_URL",
    "http://127.0.0.1:8797",
).rstrip("/")

def read_json(response):
    value = json.load(response)
    if not isinstance(value, dict):
        raise RuntimeError("Upstream returned non-object JSON")
    return value

def get_manifest():
    last_error = None

    for route in (
        "/field/v1/manifest",
        "/api/manifest",
        "/api/health",
    ):
        try:
            with urlopen(
                UPSTREAM + route,
                timeout=20,
            ) as response:
                return read_json(response)
        except Exception as error:
            last_error = error

    raise RuntimeError(
        f"RESONANT upstream unavailable: {last_error!r}"
    )

def post_search(body):
    last_error = None

    for route in (
        "/field/v1/search",
        "/api/search",
    ):
        request = Request(
            UPSTREAM + route,
            data=json.dumps(body).encode(),
            headers={
                "content-type": "application/json",
                "accept": "application/json",
            },
            method="POST",
        )

        try:
            with urlopen(
                request,
                timeout=240,
            ) as response:
                data = read_json(response)

            rows = (
                data.get("results")
                or data.get("matches")
                or data.get("items")
                or []
            )

            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict):
                        row.setdefault("vertical", "resonant")
                        row.setdefault(
                            "renderer",
                            "resonant-listing-v1",
                        )

                data["results"] = rows
                data["count"] = len(rows)
                data["vertical"] = "resonant"
                data["product"] = "RESONANT"
                data["upstream"] = UPSTREAM
                return data
        except Exception as error:
            last_error = error

    raise RuntimeError(
        f"RESONANT search unavailable: {last_error!r}"
    )

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            directory=str(ROOT),
            **kwargs,
        )

    def send_json(self, status, payload):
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
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        route = self.path.split("?", 1)[0]

        if route in {
            "/api/manifest",
            "/field/v1/manifest",
            "/api/health",
        }:
            try:
                upstream = get_manifest()
                count = int(
                    upstream.get("count")
                    or upstream.get("field_count")
                    or upstream.get("total")
                    or upstream.get("records")
                    or 0
                )
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "schema_version": 2,
                        "vertical": "resonant",
                        "product": "RESONANT",
                        "domain": CONFIG["domain"],
                        "renderer": "resonant-listing-v1",
                        "count": count,
                        "index": "resonant-upstream",
                        "upstream": UPSTREAM,
                        "upstream_manifest": upstream,
                    },
                )
            except Exception as error:
                self.send_json(
                    502,
                    {
                        "error": "RESONANT upstream unavailable",
                        "detail": repr(error),
                    },
                )
            return

        super().do_GET()

    def do_POST(self):
        route = self.path.split("?", 1)[0]

        if route not in {
            "/api/search",
            "/field/v1/search",
        }:
            self.send_json(404, {"error": "not found"})
            return

        try:
            size = int(
                self.headers.get("content-length")
                or 0
            )
            body = json.loads(self.rfile.read(size))
            self.send_json(200, post_search(body))
        except Exception as error:
            self.send_json(
                502,
                {
                    "error": "RESONANT search failed",
                    "detail": repr(error),
                },
            )

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    server = ThreadingHTTPServer(
        (args.host, args.port),
        Handler,
    )
    print(
        f"RESONANT · {UPSTREAM} · "
        f"http://{args.host}:{args.port}",
        flush=True,
    )
    server.serve_forever()

if __name__ == "__main__":
    main()
