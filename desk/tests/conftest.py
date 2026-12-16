import os
import sys
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

HOST = "127.0.0.1"
PORT = int(os.getenv("DESK_TEST_PORT", "55471"))


def _deny_network(event, args):
    if event in {"socket.connect", "socket.sendto", "socket.sendmsg"} and args[1] != (
        HOST,
        PORT,
    ):
        raise PermissionError("test network disabled")
    if (
        event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}
        and args[0] != HOST
    ):
        raise PermissionError("test DNS disabled")


sys.addaudithook(_deny_network)


@pytest.fixture(autouse=True)
def local_postgres_only(monkeypatch):
    # libpq connects outside Python's socket hooks. Require an explicit numeric peer.
    def guard(connect):
        def guarded_connect(conninfo="", **kwargs):
            params = psycopg.conninfo.conninfo_to_dict(conninfo) | kwargs
            if (
                params.get("hostaddr") != HOST
                or params.get("host") != HOST
                or str(params.get("port")) != str(PORT)
            ):
                raise PermissionError("test database must be local")
            return connect(conninfo, **kwargs)

        return guarded_connect

    for cls in (psycopg.Connection, psycopg.AsyncConnection):
        monkeypatch.setattr(cls, "connect", staticmethod(guard(cls.connect)))
    monkeypatch.setattr(psycopg, "connect", psycopg.Connection.connect)


@pytest.fixture
def connect_db():
    name = "test_" + uuid4().hex

    def connect(database=name):
        return psycopg.connect(
            host=HOST,
            hostaddr=HOST,
            port=PORT,
            user="desk_test",
            password=os.environ["DESK_TEST_PASSWORD"],
            dbname=database,
            autocommit=True,
            connect_timeout=5,
        )

    with connect("desk_test") as admin:
        target = sql.Identifier(name)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(target))
        try:
            yield connect
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(target))


@pytest.fixture
def db(connect_db):
    from desk.db import migrate

    with connect_db() as db:
        migrate(db)
        yield db
