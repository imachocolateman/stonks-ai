from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field, field_validator

DB = Connection
ID = UUID


class Cut(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    as_of: datetime
    known_revision: int = Field(ge=0)
    scope: tuple[ID, ...]

    @field_validator("as_of")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("cut requires an instant")
        return value.astimezone(UTC)


def migrate(db: DB) -> None:
    directory = Path(__file__).resolve().parents[1] / "sql"
    files = sorted(directory.glob("[0-9]*_*.sql"))
    versions = [int(path.name.split("_", 1)[0]) for path in files]
    if not files or versions != list(range(1, len(files) + 1)):
        raise ValueError("expected consecutive migration versions from 001")

    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('desk.migrate'))")
        db.execute("""
            CREATE TABLE IF NOT EXISTS schema_migration (
                version integer PRIMARY KEY,
                checksum text NOT NULL
            )
        """)
        installed = dict(
            db.execute(
                "SELECT version, checksum FROM schema_migration ORDER BY version"
            )
        )
        if list(installed) != versions[: len(installed)]:
            raise ValueError("unknown or missing migration version")
        for version, path in zip(versions, files, strict=True):
            body = path.read_bytes()
            checksum = sha256(body).hexdigest()
            if version in installed:
                if installed[version] != checksum:
                    raise ValueError(f"migration {version} checksum mismatch")
                continue
            db.execute(body.decode("utf-8"))
            db.execute(
                "INSERT INTO schema_migration VALUES (%s, %s)", (version, checksum)
            )
