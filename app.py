"""Demo application for the from-scratch HTTP server.

Run it, then try:
    curl http://127.0.0.1:8000/                 # static index page
    curl http://127.0.0.1:8000/api/health
    curl http://127.0.0.1:8000/api/users/42
    curl -X POST http://127.0.0.1:8000/api/echo \
         -H 'Content-Type: application/json' -d '{"hello": "world"}'
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from http_server import HttpServer, Request, Response, Router

router = Router()
_started_at = time.time()


@router.route("GET", "/api/health")
def health(request: Request) -> Response:
    return Response.json(
        {"status": "ok", "uptime_seconds": round(time.time() - _started_at, 1)}
    )


@router.route("GET", "/api/users/<user_id>")
def get_user(request: Request) -> Response:
    # Demo data only: a real app would look the id up in a database.
    return Response.json(
        {"id": request.params["user_id"], "name": f"User {request.params['user_id']}"}
    )


@router.route("POST", "/api/echo")
def echo(request: Request) -> Response:
    return Response.json({"you_sent": request.json()})


@router.route("GET", "/api/search")
def search(request: Request) -> Response:
    return Response.json(
        {"q": request.query.get("q", [""])[0], "results": []}
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--root",
        default=str(Path(__file__).parent / "www"),
        help="static document root (default: ./www)",
    )
    args = parser.parse_args()
    server = HttpServer(
        args.host, args.port, router=router, static_root=args.root
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
