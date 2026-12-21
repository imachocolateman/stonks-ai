"""Single-owner HTTP boundary. No private path, filename or account in a URL."""

import base64
import json
import os
import re
import stat
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from psycopg import DataError, Error, IntegrityError
from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from desk import (
    budget,
    evidence,
    exchange,
    imports,
    journal,
    reconcile,
    reports,
    review,
    scope,
    valuation,
)
from desk.db import DB, ID, Cut
from desk.exposure import ShockSet, expose
from desk.performance import BenchmarkTerms, Stream

DIST = Path(__file__).resolve().parents[1] / "web" / "dist"
UNAVAILABLE = "Check private storage and the local database; reload before retrying"


def validate_storage() -> None:
    """Both private roots must already exist, including after a restart."""
    evidence_root = Path(os.environ.get("DESK_EVIDENCE_ROOT", ""))
    export_root = Path(os.environ.get("DESK_EXPORT_ROOT", ""))
    try:
        for path in (evidence_root, export_root):
            with exchange._private(path) as directory:
                if stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
                    raise ValueError("expected mode 0700")
        a, b = evidence_root.resolve(), export_root.resolve()
        if a.is_relative_to(b) or b.is_relative_to(a):
            raise ValueError("separate directories required")
    except ValueError as exc:
        raise OSError("invalid private storage") from exc


class _Write(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    expected_revision: int = Field(ge=0)


class _Upload(_Write):
    scope: imports.ImportScope
    canonical: str = Field(min_length=1)
    original: str | None = None


class _Approval(_Write):
    preview_id: ID


class _Marks(_Write):
    marks: tuple[valuation.Mark, ...]
    original: str | None = None
    retain_until: date | None = None


class _Spend(_Write):
    spend: budget.Spend


class _ReviewInput(review.ReviewDetails):
    reviewed_at: AwareDatetime | None = None


class _Review(_Write):
    entry: _ReviewInput
    observed_at: AwareDatetime | None = None


class _Interval(_Write):
    account_id: ID
    document_id: ID
    locator: scope.Text
    streams: tuple[Stream, ...] = Field(min_length=1, max_length=3)
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    complete: Literal[True]


class _Terms(_Write):
    terms: BenchmarkTerms


class _Export(_Write):
    digest: str = Field(pattern="^[a-f0-9]{64}$")
    fy: str
    include: tuple[str, ...] = ()


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate field")
    return data


def _reject_number(value):
    raise ValueError("expected decimal string")


def _payload(request: Request, schema):
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415)
    body = request.state.body
    data = json.loads(
        body,
        object_pairs_hook=_unique,
        parse_float=_reject_number,
        parse_constant=_reject_number,
    )
    if (
        schema is _Upload
        and isinstance(data, dict)
        and isinstance(data.get("scope"), dict)
        and "original" in data["scope"]
    ):
        raise ValueError("paths not admitted")
    # JSON mode admits ISO dates and UUIDs, but not stringified revisions.
    return TypeAdapter(schema).validate_json(body, strict=True)


def _preview(db: DB, payload: _Upload):
    info = payload.scope
    with TemporaryDirectory(dir=evidence._root()) as folder:
        file = Path(folder) / "canonical"
        file.write_bytes(payload.canonical.encode())
        if payload.original is not None:
            original = Path(folder) / "original"
            original.write_bytes(base64.b64decode(payload.original, validate=True))
            info = info.model_copy(update={"original": original})
        preview = imports.preview(db, file, info)
    document = db.execute(
        "SELECT document_id FROM capture WHERE id=%s", (preview.capture_id,)
    ).fetchone()[0]
    return preview.model_dump(mode="json") | {
        "document_id": document,
        "already_approved": preview.revision != payload.expected_revision,
    }


def _current_report(db: DB, revision: int, digest: str):
    row = db.execute(
        "SELECT as_of,scope FROM report_snapshot WHERE digest=%s AND revision=%s",
        (digest, revision),
    ).fetchone()
    if row:
        snapshot = reports.report(
            db, Cut(as_of=row[0], scope=tuple(row[1]), known_revision=revision)
        )
        if snapshot.digest == digest:
            return snapshot
    raise HTTPException(409, "Rebuild report before continuing")


def _write(db: DB, owner: ID | None, revision: int, data):
    if data.expected_revision != revision:
        raise HTTPException(409, "Revision changed; refresh before continuing")
    if isinstance(data, scope.MandateDraft):
        if owner and data.owner_id != owner:
            raise ValueError("unknown owner")
        scope.onboard(db, data)
    elif not owner:
        raise ValueError("missing scope")
    elif isinstance(data, _Upload):
        return _preview(db, data)
    elif isinstance(data, _Approval):
        preview = db.execute(
            "SELECT revision FROM import_preview WHERE id=%s", (data.preview_id,)
        ).fetchone()
        if not preview or preview[0] != revision:
            raise HTTPException(409, "Preview expired")
        batch = imports.approve(db, data.preview_id, revision)
        journal.post(db, batch, batch.revision)
    elif isinstance(data, reconcile.Resolution):
        reconcile.resolve_gap(db, data)
    elif isinstance(data, _Marks):
        if data.original is not None:
            raw = base64.b64decode(data.original, validate=True)
            if not raw or sha256(raw).hexdigest() not in {
                mark.digest for mark in data.marks
            }:
                raise ValueError("unmatched original")
            evidence.store(db, raw, data.retain_until)
        valuation.record_marks(db, owner, revision, data.marks)
    elif isinstance(data, _Spend):
        budget.record_spend(db, owner, revision, data.spend)
    elif isinstance(data, _Terms):
        reports.record_terms(db, owner, revision, data.terms)
    elif isinstance(data, _Interval):
        if len(set(data.streams)) != len(data.streams):
            raise ValueError("duplicate stream")
        for stream in data.streams:
            revision = reports.record_review(
                db,
                owner,
                revision,
                stream=stream,
                **data.model_dump(exclude={"streams", "expected_revision"}),
            )
    elif isinstance(data, _Review):
        _current_report(db, revision, data.entry.digest)
        now = datetime.now(UTC)
        if any(at and at > now for at in (data.entry.reviewed_at, data.observed_at)):
            raise ValueError("future review")
        if any(
            a.action == "defer" and a.until and a.until <= now
            for a in data.entry.actions
        ):
            raise review.StaleReview("deferral expired")
        entry = review.ReviewEntry.model_validate(
            data.entry.model_dump() | {"reviewed_at": data.entry.reviewed_at or now}
        )
        review.save_review(
            db, owner, revision, entry, now=now, observed_at=data.observed_at
        )
    elif isinstance(data, _Export):
        snapshot = _current_report(db, revision, data.digest)
        bundle_id = uuid4().hex
        target = Path(os.environ["DESK_EXPORT_ROOT"]) / bundle_id
        exchange.export_actuals(db, snapshot, data.fy, target, data.include)
        try:
            manifest = exchange.verify_bundle(target, owner, data.fy)
        except ValueError as exc:
            raise OSError("cannot verify published bundle") from exc
        return {
            "bundle_id": bundle_id,
            "manifest": manifest.model_dump(mode="json", by_alias=True),
        }
    return {"revision": db.execute("SELECT revision FROM owner").fetchone()[0]}


def _dashboard(db: DB, owner: ID | None, revision: int, request: Request):
    result = {"revision": revision, "csrf": request.app.state.csrf_token}
    if not owner:
        return result
    now = datetime.now(UTC)
    as_of = (
        datetime.fromisoformat(request.headers["x-desk-as-of"])
        if "x-desk-as-of" in request.headers
        else now
    )
    if as_of.utcoffset() is None or as_of > now:
        raise ValueError("invalid report cut")
    policy = scope.scope_at(db, owner, as_of.astimezone(UTC).date(), revision)
    all_ids = tuple(row[0] for row in db.execute("SELECT id FROM account ORDER BY id"))
    selected = all_ids
    if "x-desk-accounts" in request.headers:
        selected = tuple(
            ID(item) for item in request.headers["x-desk-accounts"].split(",")
        )
        if not set(selected) <= set(all_ids):
            raise ValueError("invalid report scope")
    snapshot = reports.report(
        db, Cut(as_of=as_of, known_revision=revision, scope=selected)
    )
    closing = snapshot.valuation
    queue = review.review(db, snapshot, now)
    failed = db.execute(
        """SELECT count(DISTINCT p.id) FROM import_preview p
        JOIN row_decision d ON d.preview_id=p.id
        WHERE p.owner_id=%s AND d.status='error'
          AND NOT EXISTS (SELECT FROM import_preview newer
              WHERE newer.capture_id=p.capture_id AND newer.revision>p.revision)""",
        (owner,),
    ).fetchone()[0]
    return result | {
        "owner_id": owner,
        "policy": policy.model_dump(exclude={"accounts": {"__all__": {"private_key"}}})
        if policy
        else None,
        "account_ids": all_ids,
        "cut": snapshot.cut,
        "known_at": snapshot.known_at,
        "digest": snapshot.digest,
        "prior": snapshot.prior,
        "scorecard": snapshot.scorecard,
        "valuation": closing,
        "exposure": expose(closing, closing.sets, ShockSet()),
        "review": queue,
        "rejected_documents": failed,
    }


def _history(db: DB, row_id: str | None):
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """SELECT r.id,r.locator,r.line,d.account_id,d.id AS document_id,d.observed,
            p.revision AS preview_revision,j.revision AS posted_revision,a.status,a.reason,a.match_id,
            a.data #>> '{details,kind}' AS kind, a.data->>'effective_date' AS effective_date,
            a.data->>'gross' AS gross,a.data->>'currency' AS currency,a.data->>'quantity' AS quantity,
            d.digest,d.original_digest,a.data,r.fingerprint,d.zone,d.basis,d.source_ref,
            c.parser_version,c.mapping_version
            FROM source_row r JOIN capture c ON c.id=r.capture_id JOIN document d ON d.id=c.document_id
            JOIN row_decision a ON a.row_id=r.id JOIN import_preview p ON p.id=a.preview_id
            LEFT JOIN import_approval b ON b.preview_id=p.id LEFT JOIN journal_batch j ON j.batch_id=b.id
            WHERE a.status<>'header' AND (%s::uuid IS NULL OR r.id=%s)
              AND NOT EXISTS (SELECT FROM import_preview newer
                  WHERE newer.capture_id=p.capture_id AND newer.revision>p.revision)
            ORDER BY p.recorded_at DESC,r.line""",
            (row_id, row_id),
        )
        if row_id is None:
            return [
                {
                    k: v
                    for k, v in row.items()
                    if k
                    not in {
                        "data",
                        "fingerprint",
                        "digest",
                        "original_digest",
                        "source_ref",
                    }
                }
                for row in rows
            ]
        row = rows.fetchone()
        if not row:
            raise HTTPException(404)
        try:
            evidence.verify(db, row["digest"])
            if row["original_digest"]:
                evidence.verify(db, row["original_digest"])
            row["available"] = True
        except (OSError, ValueError):
            row["available"] = False
        row["versions"] = cur.execute(
            """SELECT e.id,e.logical_id,e.version,e.revision,e.reason,e.voided,l.role
            FROM evidence_link l JOIN event e USING (owner_id,logical_id)
            WHERE l.row_id=%s ORDER BY e.logical_id,e.version""",
            (row_id,),
        ).fetchall()
        return row


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _model_json(model: BaseModel):
    # FastAPI's default JSON-mode dump turns nested Decimals into strings before
    # the custom encoder can format them. Keep the model's UTC timestamp spelling.
    return jsonable_encoder(
        model.model_dump(by_alias=True),
        custom_encoder={
            Decimal: _decimal_text,
            datetime: lambda dt: dt.isoformat().replace("+00:00", "Z"),
        },
    )


def register(app: FastAPI, db: DB) -> None:
    # Shared connection: the lock covers the entire request, not individual SQL
    # statements. A second tab cannot nest a savepoint in another request.
    lock = Lock()

    def endpoint(schema=None):
        def handle(request: Request):
            try:
                data = _payload(request, schema) if schema else None
                validate_storage()
                with lock, db.transaction():
                    db.execute("SET LOCAL TIME ZONE 'UTC'")
                    if schema:
                        db.execute(
                            "SELECT pg_advisory_xact_lock(hashtext('desk.onboard'))"
                        )
                    owner = db.execute(
                        "SELECT id,revision FROM owner FOR UPDATE"
                    ).fetchone() or (None, 0)
                    if schema:
                        result = _write(db, *owner, data)
                    elif request.scope["path"] == "/api/history" or request.path_params:
                        row_id = request.path_params.get("id")
                        result = _history(db, str(ID(row_id)) if row_id else None)
                    else:
                        result = _dashboard(db, *owner, request)
                    return JSONResponse(
                        jsonable_encoder(
                            result,
                            custom_encoder={
                                Decimal: _decimal_text,
                                BaseModel: _model_json,
                            },
                        )
                    )
            except review.StaleReview:
                raise HTTPException(
                    409, "Review changed; refresh before continuing"
                ) from None
            except (OSError, exchange.PublicationError):
                raise HTTPException(503, UNAVAILABLE) from None
            except (
                ValueError,
                ArithmeticError,
                DataError,
                IntegrityError,
                RecursionError,
            ):
                raise HTTPException(
                    422, "Check fields, evidence and dates; no changes committed"
                ) from None
            except Error:
                raise HTTPException(503, UNAVAILABLE) from None

        return handle

    for route in ("review", "report", "history", "evidence/{id}"):
        app.get("/api/" + route)(endpoint())
    for route, schema in {
        "onboard": scope.MandateDraft,
        "previews": _Upload,
        "approvals": _Approval,
        "resolutions": reconcile.Resolution,
        "marks": _Marks,
        "spend": _Spend,
        "reviews": _Review | _Interval | _Terms,
        "exports": _Export,
    }.items():
        app.post("/api/" + route)(endpoint(schema))

    @app.get("/")
    def dashboard():
        if not (DIST / "index.html").is_file():
            raise HTTPException(503, "Build dashboard first")
        return FileResponse(DIST / "index.html")

    @app.get("/assets/{name}")
    def asset(name: str):
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]+\.(js|css)", name)
            or not (DIST / "assets" / name).is_file()
        ):
            raise HTTPException(404)
        return FileResponse(DIST / "assets" / name)
