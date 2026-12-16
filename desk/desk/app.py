from secrets import compare_digest, token_urlsafe

from fastapi import FastAPI, Request, Response

from desk.db import DB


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

    @app.middleware("http")
    async def local_owner(request: Request, call_next):
        if not _local_origin(request):
            return Response(status_code=403)
        if (request.method, request.scope["path"]) != ("GET", "/health"):
            if not _matches(
                request.cookies.get("desk_session", ""), app.state.owner_session
            ):
                return Response(status_code=403)
            if request.method not in {"GET", "HEAD"}:
                tokens = request.headers.getlist("x-csrf-token")
                if len(tokens) != 1 or not _matches(tokens[0], app.state.csrf_token):
                    return Response(status_code=403)
        return await call_next(request)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app
