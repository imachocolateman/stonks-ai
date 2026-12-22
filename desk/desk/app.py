import json
from secrets import compare_digest, token_urlsafe
from time import monotonic

from fastapi import FastAPI, Request, Response

from desk.db import DB, migrate
from desk.routes import register, validate_storage


def _local_origin(request: Request) -> bool:
    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        return False
    server = request.scope.get("server")
    if not server or not server[1]:
        return False
    scheme = request.scope["scheme"]
    port = server[1]
    suffix = "" if (scheme, port) in {("http", 80), ("https", 443)} else f":{port}"
    allowed = {host + suffix for host in ("127.0.0.1", "localhost", "[::1]")}
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or hosts[0] not in allowed:
        return False
    origins = request.headers.getlist("origin")
    if not origins and request.method in {"GET", "HEAD"}:
        return True
    return origins == [f"{scheme}://{hosts[0]}"]


def _matches(value: str, expected: str) -> bool:
    return value.isascii() and compare_digest(value, expected)


def create_app(db: DB) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.db = db
    # Process-local only; the public health response never bootstraps a session.
    app.state.owner_session = token_urlsafe(32)
    app.state.csrf_token = token_urlsafe(32)

    app.state.unlock_code = token_urlsafe(32)
    app.state.unlock_until = monotonic() + 120

    @app.middleware("http")
    async def local_owner(request: Request, call_next):
        path = request.scope["path"]
        public = (
            request.method == "GET"
            and (path in {"/health", "/"} or path.startswith("/assets/"))
        ) or (request.method == "POST" and path == "/unlock")
        if not _local_origin(request) or request.headers.get("sec-fetch-site") in {
            "cross-site",
            "same-site",
        }:
            return Response(status_code=403)
        if request.scope["query_string"]:
            return Response(status_code=400)
        if not public:
            if not _matches(
                request.cookies.get("desk_session", ""), app.state.owner_session
            ):
                return Response(status_code=403)
            if request.method not in {"GET", "HEAD"}:
                tokens = request.headers.getlist("x-csrf-token")
                if len(tokens) != 1 or not _matches(tokens[0], app.state.csrf_token):
                    return Response(status_code=403)
        if request.method == "POST":
            limit = (
                8 * 1024**2 if path in {"/api/previews", "/api/marks"} else 256 * 1024
            )
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    return Response(status_code=413)
                body.extend(chunk)
            request.state.body = bytes(body)
        return await call_next(request)

    @app.middleware("http")
    async def private_response(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        )
        return response

    @app.post("/unlock")
    async def unlock(request: Request):
        try:
            data = json.loads(request.state.body)
        except (ValueError, RecursionError):
            return Response(status_code=403)
        # One event loop, no suspension point between checking and consuming.
        if (
            not isinstance(data, dict)
            or set(data) != {"code"}
            or not isinstance(data["code"], str)
            or not app.state.unlock_code
            or monotonic() >= app.state.unlock_until
            or not _matches(data["code"], app.state.unlock_code)
        ):
            return Response(status_code=403)
        app.state.unlock_code = None
        app.state.owner_session = token_urlsafe(32)
        app.state.csrf_token = token_urlsafe(32)
        response = Response(status_code=204)
        response.set_cookie(
            "desk_session", app.state.owner_session, httponly=True, samesite="strict"
        )
        return response

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    register(app, db)
    return app


def main() -> None:
    import os
    import socket
    from pathlib import Path

    import uvicorn

    try:
        validate_storage()
    except OSError:
        raise SystemExit(
            "Check DESK_EVIDENCE_ROOT and DESK_EXPORT_ROOT before launch"
        ) from None

    if (
        not Path(__file__)
        .resolve()
        .parents[1]
        .joinpath("web/dist/index.html")
        .is_file()
    ):
        raise SystemExit("Build web/ first")
    with socket.socket() as listener, open("/dev/tty", "w") as terminal:
        listener.bind(("127.0.0.1", 0))
        with DB.connect(
            host="127.0.0.1",
            hostaddr="127.0.0.1",
            port=int(os.environ["DESK_DB_PORT"]),
            user=os.environ["DESK_DB_USER"],
            dbname=os.environ["DESK_DB_NAME"],
            password=os.environ["DESK_DB_PASSWORD"],
            autocommit=True,
        ) as db:
            migrate(db)
            app = create_app(db)
            print(
                f"http://127.0.0.1:{listener.getsockname()[1]}  One-time code (120s): {app.state.unlock_code}",
                file=terminal,
                flush=True,
            )
            config = uvicorn.Config(
                app,
                proxy_headers=False,
                access_log=False,
                ws="none",
                log_level="critical",
            )
            uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    from psycopg import Error

    try:
        main()
    except (Error, OSError, ValueError, KeyError):
        raise SystemExit(
            "Desk stopped; check terminal, local configuration and database"
        ) from None
