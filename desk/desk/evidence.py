"""Private content-addressed originals. Never persist the supplied path."""

import os
import stat
import tempfile
from datetime import date
from hashlib import sha256
from pathlib import Path

from desk.db import DB


def _root() -> Path:
    root = Path(os.environ.get("DESK_EVIDENCE_ROOT", ""))
    if not root.is_absolute() or root.resolve().is_relative_to(
        Path(__file__).resolve().parents[2]
    ):
        raise ValueError("private evidence directory required outside checkout")
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("private evidence directory required")
    return root


def _verify(path: Path, digest: str, size: int) -> None:
    try:
        info = path.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077
            and info.st_size == size
            and sha256(path.read_bytes()).hexdigest() == digest
        ):
            return
    except FileNotFoundError:
        pass
    raise ValueError("evidence integrity failure")


def verify(db: DB, digest: str) -> None:
    row = db.execute(
        "SELECT size_bytes FROM blob WHERE digest=%s AND unavailable_at IS NULL AND (retain_until IS NULL OR retain_until >= CURRENT_DATE)",
        (digest,),
    ).fetchone()
    if not row:
        raise ValueError("evidence unavailable")
    _verify(_root() / digest, digest, row[0])


def store(db: DB, data: bytes, retain_until: date | None) -> str:
    """Called under the owner's transaction lock; retain the shortest permission."""
    digest = sha256(data).hexdigest()
    root = _root()
    target = root / digest
    existing = db.execute(
        "SELECT unavailable_at, retain_until < CURRENT_DATE FROM blob WHERE digest=%s",
        (digest,),
    ).fetchone()
    if existing and (existing[0] or existing[1]):
        raise ValueError("evidence unavailable")
    if not existing and not target.exists():
        with tempfile.NamedTemporaryFile(dir=root, delete_on_close=False) as temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            _verify(Path(temp.name), digest, len(data))
            os.replace(temp.name, target)
            directory = os.open(root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    _verify(target, digest, len(data))
    db.execute(
        """INSERT INTO blob (digest,size_bytes,retain_until) VALUES (%s,%s,%s)
        ON CONFLICT (digest) DO UPDATE SET retain_until=least(blob.retain_until, excluded.retain_until)""",
        (digest, len(data), retain_until),
    )
    return digest


def expire(db: DB) -> int:
    """Tombstone first. A retry also removes bytes left by interrupted deletion."""
    with db.transaction():
        db.execute("SELECT id FROM owner FOR UPDATE")
        expired = db.execute("""UPDATE blob SET unavailable_at=clock_timestamp()
            WHERE retain_until < CURRENT_DATE AND unavailable_at IS NULL""").rowcount
    for (digest,) in db.execute(
        "SELECT digest FROM blob WHERE unavailable_at IS NOT NULL"
    ):
        (_root() / digest).unlink(missing_ok=True)
    return expired
