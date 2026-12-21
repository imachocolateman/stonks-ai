"""Offline recovery for a trusted local desk and a fresh, isolated PostgreSQL 17 DB."""

import os
import re
import stat
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from itertools import combinations
from pathlib import Path
from typing import Literal
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from desk import evidence
from desk.db import DB, Cut, migrate
from desk.exchange import _private, _publish
from desk.imports import ImportScope, approve, preview
from desk.jobs import _check_import_proof
from desk.journal import post, replace_opening
from desk.reports import report
from desk.review import review
from desk.scope import Interval

PROJECT = Path(__file__).resolve().parents[1]
LIMIT = 64 * 1024 * 1024
FORMAT = b"desk.backup/1"


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )


class Member(_Record):
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    size: int = Field(ge=0, le=LIMIT)


class BackupManifest(_Record):
    created_at: AwareDatetime
    database: str
    evidence_root: str
    postgres: Literal[17]
    lock_digest: str
    migrations: tuple[str, ...]
    policies: tuple[int, ...]
    dump: Member
    blobs: tuple[Member, ...]


class RestoreResult(_Record):
    manifest: BackupManifest
    report_digests: tuple[str, ...]
    acknowledged: int
    replayed: int
    unavailable: int


def _read(path: Path, limit: int) -> bytes:
    with (
        _private(path.parent) as directory,
        os.fdopen(
            os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            ),
            "rb",
        ) as f,
    ):
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            raise ValueError("expected bounded private regular file")
        body = f.read(limit + 1)
        if len(body) != info.st_size:
            raise ValueError("file changed")
        return body


def _cipher(target: Path, root: Path) -> AESGCM:
    path = Path(os.environ["DESK_BACKUP_KEY_FILE"])
    directories = (path.parent.resolve(), target.parent.resolve(), root)
    if any(
        a.is_relative_to(b) or b.is_relative_to(a)
        for a, b in combinations(directories, 2)
    ):
        raise ValueError("separate recovery key, archive and evidence required")
    key = _read(path, 32)
    if len(key) != 32:
        raise ValueError("expected a 256-bit recovery key")
    return AESGCM(key)


def _tools(db: DB, tool: str) -> tuple[list[str], dict[str, str]]:
    info = db.info
    if (
        not db.autocommit
        or info.transaction_status != TransactionStatus.IDLE
        or info.server_version // 10000 != 17
        or info.host != "127.0.0.1"
        or info.hostaddr != "127.0.0.1"
        or not re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", info.dbname)
    ):
        raise ValueError("idle local PostgreSQL 17 required")
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
    command = [tool]
    if os.getenv("DESK_TEST_COMPOSE_TOOLS") == "1":
        if info.user != "desk_test" or not re.fullmatch(
            "test_[0-9a-f]{32}", info.dbname
        ):
            raise ValueError("Compose is for disposable tests only")
        compose = ["docker", "compose", "-f", str(PROJECT / "compose.yaml")]
        env.update(
            {
                key: os.environ[key]
                for key in (
                    "DESK_TEST_PASSWORD",
                    "DESK_TEST_PORT",
                    "COMPOSE_PROJECT_NAME",
                )
                if key in os.environ
            }
        )
        port = subprocess.check_output(
            [*compose, "port", "postgres", "5432"], env=env, stderr=subprocess.DEVNULL
        )
        if port.strip() != f"127.0.0.1:{info.port}".encode():
            raise ValueError("wrong test database")
        command = [*compose, "exec", "-T", "postgres", tool]
    else:
        env.update(
            PGHOST="127.0.0.1",
            PGHOSTADDR="127.0.0.1",
            PGPORT=str(info.port),
        )
    version = subprocess.check_output(
        [*command, "--version"], env=env, stderr=subprocess.DEVNULL
    )
    if not version.startswith(f"{tool} (PostgreSQL) 17.".encode()):
        raise ValueError("matching PostgreSQL 17 tools required")
    if command == [tool]:
        env["PGPASSWORD"] = info.password
    return [
        *command,
        "--no-password",
        "--username",
        info.user,
        "--dbname",
        info.dbname,
    ], env


def _dump(command: list[str], env: dict[str, str], snapshot: str) -> bytes:
    with subprocess.Popen(
        [*command, "--format=custom", "--compress=0", "--snapshot", snapshot],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        data = process.stdout.read(LIMIT + 1)
        if len(data) > LIMIT:
            process.kill()
            raise ValueError("backup too large")
        if process.wait() != 0 or not data.startswith(b"PGDMP"):
            raise ValueError("pg_dump failed")
        return data


def _migrations() -> tuple[str, ...]:
    return tuple(
        p.read_bytes().decode() for p in sorted((PROJECT / "sql").glob("[0-9]*_*.sql"))
    )


def _lock_digest() -> str:
    return sha256((PROJECT / "uv.lock").read_bytes()).hexdigest()


def _schema(db: DB, migrations: tuple[str, ...]) -> None:
    versions = list(
        db.execute("SELECT version,checksum FROM schema_migration ORDER BY version")
    )
    if not migrations or versions != [
        (n, sha256(body.encode()).hexdigest()) for n, body in enumerate(migrations, 1)
    ]:
        raise ValueError("migration mismatch")


def _policies(db: DB) -> tuple[int, ...]:
    return tuple(
        r
        for (r,) in db.execute("SELECT revision FROM mandate_version ORDER BY revision")
    )


def _blobs(db: DB) -> tuple[Member, ...]:
    return tuple(
        Member(digest=d, size=s)
        for d, s in db.execute(
            "SELECT digest,size_bytes FROM blob WHERE unavailable_at IS NULL ORDER BY digest"
        )
    )


def backup(db: DB, target: Path) -> BackupManifest:
    command, env = _tools(db, "pg_dump")
    root = evidence._root().resolve()
    cipher = _cipher(target, root)
    migrations = _migrations()
    with _private(target.parent) as directory, db.transaction():
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        if target.name in os.listdir(directory):
            raise FileExistsError("archive exists")
        db.execute("SELECT pg_advisory_xact_lock(hashtext('desk.migrate'))")
        # SHARE blocks writers (including expiry and job claims), not pg_dump readers.
        tables = [
            sql.Identifier("public", name)
            for (name,) in db.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
            )
        ]
        if not tables:
            raise ValueError("migration mismatch")
        db.execute(
            sql.SQL("LOCK TABLE {} IN SHARE MODE NOWAIT").format(
                sql.SQL(",").join(tables)
            )
        )
        _schema(db, migrations)
        snapshot = db.execute("SELECT pg_export_snapshot()").fetchone()[0]
        dump = _dump(command, env, snapshot)
        manifest = BackupManifest(
            created_at=datetime.now(UTC),
            database=db.info.dbname,
            evidence_root=str(root),
            postgres=17,
            lock_digest=_lock_digest(),
            migrations=migrations,
            policies=_policies(db),
            dump=Member(digest=sha256(dump).hexdigest(), size=len(dump)),
            blobs=_blobs(db),
        )
        header = manifest.model_dump_json().encode()
        if len(header) + len(dump) + sum(m.size for m in manifest.blobs) + 4 > LIMIT:
            raise ValueError("backup too large")
        parts = [len(header).to_bytes(4), header, dump]
        for member in manifest.blobs:
            evidence.verify(db, member.digest)
            data = _read(root / member.digest, member.size)
            if sha256(data).hexdigest() != member.digest:
                raise ValueError("changed evidence")
            parts.append(data)
        nonce = os.urandom(12)
        encrypted = cipher.encrypt(nonce, b"".join(parts), FORMAT)
        stage = ".backup-" + uuid4().hex
        fd = os.open(
            stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(nonce)
                out.write(encrypted)
                out.flush()
                os.fsync(out.fileno())
            _publish(directory, stage, target.name)
        except BaseException:
            os.unlink(stage, dir_fd=directory)
            raise
        os.fsync(directory)
        return manifest


def _unpack(target: Path, root: Path) -> tuple[BackupManifest, bytes, list[bytes]]:
    cipher = _cipher(target, root)
    archive = _read(target, LIMIT + 28)
    try:
        plain = cipher.decrypt(archive[:12], archive[12:], FORMAT)
    except (InvalidTag, ValueError):
        raise ValueError("archive authentication failed") from None
    offset = int.from_bytes(plain[:4]) + 4
    manifest = BackupManifest.model_validate_json(plain[4:offset])
    if manifest.migrations != _migrations() or manifest.lock_digest != _lock_digest():
        raise ValueError("incompatible migration or version")
    parts = []
    for member in (manifest.dump, *manifest.blobs):
        data = plain[offset : offset + member.size]
        if len(data) != member.size or sha256(data).hexdigest() != member.digest:
            raise ValueError("archive checksum mismatch")
        offset += member.size
        parts.append(data)
    if offset != len(plain):
        raise ValueError("unexpected archive data")
    return manifest, parts[0], parts[1:]


def _replay_files(db: DB, root: Path, manifest: BackupManifest) -> tuple[int, int]:
    available = {m.digest for m in manifest.blobs}
    replayed = unavailable = 0
    with db.cursor(row_factory=dict_row) as cursor:
        for fields in cursor.execute("""SELECT d.owner_id,d.account_id,d.source_ref,d.period,d.basis,
                d.zone,d.issued,d.observed,d.rights,d.retain_until,c.parser_version,c.mapping_version,
                d.digest,d.original_digest,b.batch_id,b.replaced_opening_id,b.reason,b.revision
            FROM journal_batch b JOIN import_approval a ON a.id=b.batch_id
            JOIN import_preview p ON p.id=a.preview_id JOIN capture c ON c.id=p.capture_id
            JOIN document d ON d.id=c.document_id ORDER BY b.revision"""):
            digest = fields.pop("digest")
            original = fields.pop("original_digest")
            if digest not in available or (original and original not in available):
                unavailable += 1
                continue
            batch_id = fields.pop("batch_id")
            opening = fields.pop("replaced_opening_id")
            reason = fields.pop("reason")
            revision = fields.pop("revision")
            fields["period"] = Interval.from_dates(fields["period"])
            scope = ImportScope(
                **fields, original=root / original if original else None
            )
            p = preview(db, root / digest, scope)
            batch = approve(db, p.id, p.revision)
            if batch.id != batch_id:
                raise ValueError("approval mismatch")
            actual = (
                replace_opening(db, batch, opening, reason, batch.revision)
                if opening
                else post(db, batch, batch.revision)
            )
            if actual != revision:
                raise ValueError("posting mismatch")
            replayed += 1
    return replayed, unavailable


def _controls(db: DB, now: datetime) -> tuple:
    counts = db.execute("""SELECT (SELECT count(*) FROM event), (SELECT count(*) FROM spend),
             (SELECT count(*) FROM revision), (SELECT count(*) FROM job)""").fetchone()
    snapshots = {}
    for revision, at, scope, digest in db.execute(
        "SELECT revision,as_of,scope,digest FROM report_snapshot ORDER BY digest"
    ):
        rebuilt = report(db, Cut(as_of=at, known_revision=revision, scope=tuple(scope)))
        if rebuilt.digest != digest:
            raise ValueError("report mismatch")
        snapshots[digest] = tuple(a.key for a in review(db, rebuilt, now).items)
    return counts, snapshots


def restore_check(target: Path, empty_db: DB) -> RestoreResult:
    db = empty_db
    root = evidence._root().resolve()
    manifest, dump, files = _unpack(target, root)
    if db.info.dbname == manifest.database or str(root) == manifest.evidence_root:
        raise ValueError("never restore over source")
    command, env = _tools(db, "pg_restore")
    with _private(root) as directory:
        if (
            os.listdir(directory)
            or db.execute("""SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public','information_schema') AND nspname !~ '^pg_'
            UNION ALL SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace
            UNION ALL SELECT 1 FROM pg_type WHERE typnamespace='public'::regnamespace
            UNION ALL SELECT 1 FROM pg_proc WHERE pronamespace='public'::regnamespace
            UNION ALL SELECT 1 FROM pg_largeobject_metadata
            UNION ALL SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
            UNION ALL SELECT 1 FROM pg_extension WHERE extname!='plpgsql' LIMIT 1""").fetchone()
        ):
            raise ValueError("expected empty database and evidence root")
        process = subprocess.run(
            [*command, "--single-transaction", "--no-owner", "--no-privileges"],
            env=env,
            check=False,
            input=dump,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if process.returncode:
            raise ValueError("pg_restore failed")
        with db.transaction():
            db.execute("SET LOCAL TIME ZONE 'UTC'")
            _schema(db, manifest.migrations)
            migrate(db)
            if _blobs(db) != manifest.blobs or _policies(db) != manifest.policies:
                raise ValueError("restore inventory mismatch")
            if db.execute("""SELECT 1 FROM blob WHERE unavailable_at IS NULL
                    AND retain_until < (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date LIMIT 1""").fetchone():
                raise ValueError("expired evidence in archive")
            for member, data in zip(manifest.blobs, files, strict=True):
                with os.fdopen(
                    os.open(
                        member.digest,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                        dir_fd=directory,
                    ),
                    "wb",
                ) as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                evidence.verify(db, member.digest)
            os.fsync(directory)
            with db.transaction(force_rollback=True):
                before = _controls(db, manifest.created_at)
                replayed, unavailable = _replay_files(db, root, manifest)
                if _controls(db, manifest.created_at) != before:
                    raise ValueError("replay changed controls")
            # Never dispatch new work here. Only acknowledge proven expired imports.
            expired = [
                row[0]
                for row in db.execute("""SELECT id FROM job WHERE status='running'
                AND completed_at IS NOT NULL AND lease_until<=clock_timestamp()
                AND work_key LIKE 'import:%' FOR UPDATE""")
            ]
            for job_id in expired:
                _check_import_proof(db, job_id)
            acknowledged = db.execute(
                """UPDATE job SET status='succeeded',lease_until=NULL,last_error=NULL
                 WHERE id=ANY(%s)""",
                (expired,),
            ).rowcount
    return RestoreResult(
        manifest=manifest,
        report_digests=tuple(before[1]),
        acknowledged=acknowledged,
        replayed=replayed,
        unavailable=unavailable,
    )
