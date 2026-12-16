import asyncio
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from pydantic import ValidationError

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ORIGIN = "http://127.0.0.1:8000"


def request(app, method, path, *, peer="127.0.0.1", headers=None):
    async def send():
        transport = httpx.ASGITransport(app=app, client=(peer, 12345))
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
            return await client.request(method, path, headers=headers)

    return asyncio.run(send())


def owner(app):
    return {
        "Origin": ORIGIN,
        "Cookie": f"desk_session={app.state.owner_session}",
        "X-CSRF-Token": app.state.csrf_token,
    }


@pytest.fixture
def local_only_case(db, connect_db):
    from desk.app import create_app
    from desk.db import migrate
    from desk.jobs import run_one

    migrate(db)
    app = create_app(db)
    health = request(app, "GET", "/health")
    foreign = request(
        app, "POST", "/health", headers=owner(app) | {"Origin": "https://other.invalid"}
    )
    webhook = request(app, "POST", "/webhook/signal", headers=owner(app))
    db.execute("INSERT INTO job (work_key) VALUES ('unique')")
    ready = Barrier(2, timeout=5)

    def race():
        with connect_db() as worker:
            ready.wait()
            return run_one(worker, NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(race) for _ in range(2)]
        claims = sum(result.result() for result in results)

    versions = db.execute("SELECT version FROM schema_migration ORDER BY version")
    files = Path(__file__).parents[1].joinpath("sql").glob("[0-9]*_*.sql")
    return SimpleNamespace(
        health=health.status_code,
        foreign_origin_write=foreign.status_code,
        webhook=webhook.status_code,
        broker_imports=[
            m for m in sys.modules if m.split(".")[0] in {"moomoo", "futu", "src"}
        ],
        schema_versions=[v for (v,) in versions],
        expected_migrations=sorted(int(f.name.split("_")[0]) for f in files),
        claim_count=claims,
    )


def test_local_only(local_only_case):
    r = local_only_case
    assert (r.health, r.foreign_origin_write, r.webhook) == (200, 403, 404)
    assert (
        r.broker_imports == []
        and r.schema_versions == r.expected_migrations
        and r.claim_count == 1
    )


def test_network_denied():
    with pytest.raises(PermissionError):
        socket.create_connection(("127.0.0.1", 1))
    with pytest.raises(PermissionError):
        psycopg.connect(host="127.0.0.1", port=1)


def test_local_boundary(db):
    from desk.app import create_app

    app = create_app(db)
    assert app.openapi_url is app.docs_url is app.redoc_url is None
    assert request(app, "GET", "/health").json() == {"status": "ok"}
    assert request(app, "POST", "/health", headers=owner(app)).status_code == 405
    assert request(app, "GET", "/health", peer="192.0.2.2").status_code == 403
    for host in (
        "example.invalid",
        "localhost.evil.invalid",
        "127.0.0.1:bad",
        "127.0.0.1:8888",
    ):
        assert request(app, "GET", "/health", headers={"Host": host}).status_code == 403

    @app.api_route("/private", methods=["POST", "GET"])
    def private():
        return True

    headers = owner(app)
    assert request(app, "GET", "/private").status_code == 403
    assert (
        request(
            app, "GET", "/private", headers={"Cookie": headers["Cookie"]}
        ).status_code
        == 200
    )
    assert request(app, "POST", "/private", headers=headers).status_code == 200
    for field in headers:
        missing = headers.copy()
        del missing[field]
        assert request(app, "POST", "/private", headers=missing).status_code == 403
    for field, bad in (
        ("Cookie", "desk_session=wrong"),
        ("X-CSRF-Token", "wrong"),
        ("Origin", "null"),
        ("Origin", "http://127.0.0.1:8001"),
    ):
        assert (
            request(app, "POST", "/private", headers=headers | {field: bad}).status_code
            == 403
        )


def test_migrate_rejects_changed_or_unknown_versions(db):
    from desk.db import migrate

    with db.transaction(force_rollback=True):
        db.execute(
            "UPDATE schema_migration SET checksum = repeat('0', 64) WHERE version = 1"
        )
        with pytest.raises(ValueError, match="checksum"):
            migrate(db)
    db.execute("INSERT INTO schema_migration VALUES (9999, repeat('0',64))")
    with pytest.raises(ValueError, match="version"):
        migrate(db)


def test_cut_is_strict_utc_and_immutable():
    from desk.db import DB, ID, Cut

    assert DB is psycopg.Connection and isinstance(uuid4(), ID)
    cut = Cut(as_of=NOW, known_revision=0, scope=(uuid4(),))
    with pytest.raises(ValidationError):
        cut.known_revision = 2
    with pytest.raises(ValidationError):
        Cut(as_of=NOW.replace(tzinfo=None), known_revision=0, scope=())
    with pytest.raises(ValidationError):
        Cut(as_of=NOW, known_revision="0", scope=())


def test_skip_locked_and_retry_limit(db, connect_db):
    from desk.jobs import LEASE, run_one

    db.execute(
        "INSERT INTO job (work_key, checkpoint) VALUES ('unknown', '{\"step\": 2}')"
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute("INSERT INTO job (work_key) VALUES ('unknown')")
    with connect_db() as worker, db.transaction():
        db.execute("SELECT * FROM job FOR UPDATE")
        worker.execute("SET lock_timeout = '500ms'")
        assert not run_one(worker, NOW)
    for i in range(3):
        assert run_one(db, NOW + i * LEASE)
    assert not run_one(db, NOW + 4 * LEASE)
    status, attempts, checkpoint, error = db.execute(
        "SELECT status, attempts, checkpoint, last_error FROM job"
    ).fetchone()
    assert (status, attempts, checkpoint) == ("failed", 3, {"step": 2})
    assert error


def test_lease_expiry_and_stale_completion(db):
    from desk.jobs import LEASE, _claim, _finish, run_one

    db.execute("INSERT INTO job (work_key) VALUES ('crashed')")
    first = _claim(db, NOW)
    assert first and not run_one(db, NOW + LEASE / 2)
    assert _claim(db, NOW + LEASE)
    assert not _finish(db, first, NOW + LEASE)
    assert _claim(db, NOW + 2 * LEASE)
    assert run_one(db, NOW + 3 * LEASE)
    assert not run_one(db, NOW + 4 * LEASE)
    assert db.execute(
        "SELECT status, attempts, last_error IS NOT NULL FROM job"
    ).fetchone() == ("failed", 3, True)


def test_completion_fenced_with_domain_transaction(db):
    from desk.jobs import LEASE, _claim, _finish, _mark_completed

    db.execute("INSERT INTO job (work_key) VALUES ('leased')")
    first = _claim(db, NOW)
    second = _claim(db, NOW + LEASE)
    with pytest.raises(ValueError, match="lease"), db.transaction():
        db.execute("UPDATE job SET checkpoint = '1'")
        _mark_completed(db, first, NOW + LEASE)
    assert db.execute("SELECT checkpoint, completed_at FROM job").fetchone() == (
        None,
        None,
    )
    with db.transaction():
        _mark_completed(db, second, NOW + LEASE)
    assert _finish(db, second, NOW + LEASE)
    assert db.execute("SELECT status FROM job").fetchone() == ("succeeded",)


def test_terminal_marker_recovers_even_on_third_crash(db):
    from desk.jobs import LEASE, _claim, _mark_completed, run_one

    db.execute("INSERT INTO job (work_key) VALUES ('committed')")
    for i in range(3):
        claim = _claim(db, NOW + i * LEASE)
        assert claim
    # A domain transaction committed the terminal marker, but the worker died before ack.
    done = NOW + 2 * LEASE
    with db.transaction():
        _mark_completed(db, claim, done)
    assert run_one(db, NOW + 3 * LEASE)
    assert not run_one(db, NOW + 4 * LEASE)
    assert db.execute(
        "SELECT status, attempts, completed_at, last_error FROM job"
    ).fetchone() == ("succeeded", 3, done, None)
