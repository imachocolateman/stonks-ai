"""Single local worker. No implicit admissions, remote sources or approval prompts."""

import os
from datetime import UTC, datetime
from time import sleep

from psycopg import Error

from desk import evidence
from desk.db import DB, migrate
from desk.jobs import run_one


def main() -> None:
    evidence._root()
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
        while True:
            if not run_one(db, datetime.now(UTC)):
                sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (Error, OSError, ValueError, KeyError):
        raise SystemExit(
            "Worker stopped; check local configuration and database"
        ) from None
