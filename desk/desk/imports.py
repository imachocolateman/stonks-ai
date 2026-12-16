"""Canonical reviewed evidence -> revision-bound decisions, never postings."""

import csv
import io
import json
import re
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationError,
    model_validator,
)

from desk import evidence
from desk.db import DB, ID
from desk.scope import Alias, Exact, Interval, Text, next_revision, resolve, scope_at

HEADER = (
    "account_ref,source_ref,locator,kind,external_id,effective_date,settlement_date,"
    "instrument_ref,quantity,currency,gross,fee,group_ref,details_json"
)
Currency = Literal["AUD", "USD"]
Basis = Literal["settled", "trade_date", "pending", "available"]


def _decimal_text(value: object) -> object:
    if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("expected decimal string")
    return value


Amount = Annotated[
    Exact,
    BeforeValidator(_decimal_text),
    PlainSerializer(
        lambda value: format(value, "f"), return_type=str, when_used="json"
    ),
]
Positive = Annotated[Amount, Field(gt=0)]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class ImportScope(_Record):
    owner_id: ID
    account_id: ID
    source_ref: Text
    period: Interval
    basis: Basis
    zone: Text
    issued: date | None
    observed: AwareDatetime
    rights: Text
    retain_until: date | None
    parser_version: Literal["canonical/1"]
    mapping_version: Literal["reviewed/1"]
    original: Path | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.period.end is None:
            raise ValueError("document needs a finite period")
        try:
            ZoneInfo(self.zone)
        except ZoneInfoNotFoundError:
            raise ValueError("unknown time zone") from None
        return self


class _Details(_Record):
    component: Text | None = None
    reference: Text | None = None
    sequence: int | None = Field(default=None, ge=0)


class Fill(_Details):
    kind: Literal["buy", "sell"]
    price: Positive
    executed_at: AwareDatetime | None = None
    parcel_ref: Text | None = None


class Cash(_Details):
    kind: Literal["deposit", "withdrawal", "fee", "opening_cash", "opening_units"]
    acquired: date | None = None
    basis_aud: Amount | None = Field(default=None, ge=0)


class Settlement(_Details):
    kind: Literal["settlement"]
    execution_ref: Text


class Exchange(_Details):
    kind: Literal["fx"]
    received_currency: Currency
    received: Positive
    rate: Positive
    fee_included: bool
    spread: Amount | None = Field(default=None, ge=0)


class Income(_Details):
    kind: Literal["dividend", "distribution", "interest"]
    withheld: Amount = Field(ge=0)
    franking: Amount | None = Field(default=None, ge=0)
    entitlement: date | None = None
    payment: date | None = None


class Reinvestment(_Details):
    kind: Literal["drp"]
    distribution_ref: Text
    direct: bool | None = None


class Split(_Details):
    kind: Literal["split"]
    numerator: Positive
    denominator: Positive


class Adjustment(_Details):
    kind: Literal["basis_adjustment", "classification"]
    authority: Text
    period: Interval
    allocation_ref: Text
    supersedes: Text | None = None


class Transfer(_Details):
    kind: Literal["transfer"]
    reference: Text
    counterparty_ref: Text
    parcel_ref: Text | None = None


class Award(_Details):
    kind: Literal["award"]
    plan: Text
    grant: Text
    tranche: Text
    action: Literal[
        "allocation", "vest", "release", "delivery", "lapse", "withholding", "clearance"
    ]
    restriction: Literal["restricted", "cleared", "unknown"] = "unknown"
    expiry: date | None = None
    ess_ref: Text | None = None


class Control(_Details):
    kind: Literal["control"]
    dimension: Literal["cash", "units", "award"]
    basis: Basis
    precision: int = Field(ge=0, le=18)
    cut: AwareDatetime | None = None
    rounding: Literal["half_even", "half_up"] | None = None
    exhaustive: bool | None = None
    tranche: Text | None = None


class Movement(_Record):
    external_id: Text | None
    effective_date: date
    settlement_date: date | None
    instrument_ref: Text | None
    quantity: Amount | None
    currency: Currency | None
    gross: Amount | None
    fee: Amount | None = Field(ge=0)
    details: Annotated[
        Fill
        | Cash
        | Settlement
        | Exchange
        | Income
        | Reinvestment
        | Split
        | Adjustment
        | Transfer
        | Award
        | Control,
        Field(discriminator="kind"),
    ]

    @property
    def kind(self) -> str:
        return self.details.kind

    @model_validator(mode="after")
    def dimensions(self) -> Self:
        q, g = self.quantity, self.gross
        cash = g is not None
        units = q is not None
        if cash != (self.currency is not None) or (not cash and self.fee is not None):
            raise ValueError("missing cash dimension")
        if units and not self.instrument_ref:
            raise ValueError("missing instrument")
        if self.settlement_date and self.settlement_date < self.effective_date:
            raise ValueError("invalid settlement")
        match self.kind:
            case "buy" | "sell" | "drp":
                selling = self.kind == "sell"
                valid = (
                    units
                    and cash
                    and (q < 0 < g if selling else g < 0 < q)
                    and self.fee is not None
                )
            case "deposit" | "withdrawal" | "fee" | "opening_cash" | "settlement":
                valid = (
                    cash
                    and not units
                    and (
                        self.kind in ("opening_cash", "settlement")
                        or (g > 0 if self.kind == "deposit" else g < 0)
                    )
                )
            case "opening_units" | "award":
                valid = units and q > 0
            case "fx":
                valid = (
                    cash
                    and not units
                    and g < 0
                    and self.currency != self.details.received_currency
                    and self.fee is not None
                )
            case "dividend" | "interest" | "distribution":
                valid = (
                    cash
                    and not units
                    and g >= self.details.withheld
                    and (self.kind == "interest" or self.instrument_ref)
                )
            case "split":
                valid = self.instrument_ref and not cash
            case "basis_adjustment" | "classification":
                valid = self.instrument_ref and cash
            case "transfer":
                valid = units != cash and (q if units else g) != 0
            case "control":
                valid = (
                    units != cash
                    and (self.details.dimension == "cash") == cash
                    and self.fee is None
                    and (self.details.dimension != "award" or self.details.tranche)
                )
        if not valid:
            raise ValueError("invalid movement")
        return self


class Row(_Record):
    id: ID
    line: int
    locator: str
    fingerprint: str
    status: Literal[
        "header", "candidate", "control", "corroboration", "quarantine", "error"
    ]
    reason: str | None = None
    group_ref: str | None = None
    instrument_id: ID | None = None
    data: Movement | None = None
    match_id: ID | None = None

    def quarantine(self, reason: str) -> Self:
        return self.model_copy(
            update={"status": "quarantine", "reason": reason, "match_id": None}
        )


class _Context(_Record):
    id: ID
    owner_id: ID
    account_id: ID
    revision: int
    capture_id: ID
    digest: str
    original_digest: str | None
    parser_version: str
    mapping_version: str


class Preview(_Context):
    rows: tuple[Row, ...]


class CandidateGroup(_Record):
    group_ref: Text
    rows: tuple[Row, ...]


class Batch(_Context):
    preview_id: ID
    groups: tuple[CandidateGroup, ...]
    controls: tuple[Row, ...]
    quarantines: tuple[Row, ...]
    corroborations: tuple[Row, ...]


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _movement(fields: dict[str, str]) -> Movement:
    details = json.loads(fields["details_json"], object_pairs_hook=_unique)
    if (
        not isinstance(details, dict)
        or "kind" in details
        or "\\u0000" in json.dumps(details)
    ):
        raise ValueError("invalid details")
    details["kind"] = fields["kind"]
    for name in ("effective_date", "settlement_date"):
        if fields[name] and not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}", fields[name]
        ):
            raise ValueError("invalid date")
    data = {
        key: fields[key] or None for key in Movement.model_fields if key != "details"
    }
    return Movement.model_validate_json(
        json.dumps(data | {"details": details}, allow_nan=False)
    )


def _parse_row(
    db: DB, scope: ImportScope, revision: int, fields: dict[str, str], row: Row
) -> Row:
    if (
        fields["account_ref"] != str(scope.account_id)
        or fields["source_ref"] != scope.source_ref
    ):
        return row.quarantine("wrong_scope")
    if scope.original:
        if not re.fullmatch(
            r"(page:[1-9][0-9]*/item:[1-9][0-9]*|line:[1-9][0-9]*/item:[1-9][0-9]*)",
            row.locator,
        ):
            return row.quarantine("invalid_locator")
    elif row.locator != f"line:{row.line}":
        return row.quarantine("invalid_locator")
    if (
        not row.group_ref
        or row.group_ref.strip() != row.group_ref
        or not row.group_ref.isprintable()
    ):
        return row.quarantine("invalid_group")
    try:
        data = _movement(fields)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, ValidationError) and any(
            error["type"] == "union_tag_invalid" for error in exc.errors()
        ):
            return row.quarantine("unsupported_kind")
        return row.quarantine("invalid_row")
    row = row.model_copy(update={"data": data})
    on = data.effective_date
    if on not in scope.period.dates():
        return row.quarantine("outside_period")
    snapshot = scope_at(db, scope.owner_id, on, revision)
    account = (
        next((a for a in snapshot.accounts if a.id == scope.account_id), None)
        if snapshot
        else None
    )
    if not account or account.disposition(on) != "included":
        return row.quarantine("excluded_account")
    if data.instrument_ref:
        try:
            venue, value = data.instrument_ref.split(":", 1)
            alias = Alias(
                owner_id=scope.owner_id,
                namespace="ticker",
                venue=venue,
                value=value,
                known_revision=revision,
            )
        except ValueError:
            return row.quarantine("invalid_alias")
        identity = resolve(db, alias, on)
        if identity is None:
            return row.quarantine("unresolved_alias")
        row = row.model_copy(update={"instrument_id": identity})
    return row.model_copy(
        update={"status": "control" if data.kind == "control" else "candidate"}
    )


def _parse(db: DB, body: bytes, scope: ImportScope, revision: int) -> list[Row]:
    def raw(line: int, data: bytes, status: str, reason: str | None = None) -> Row:
        return Row(
            id=uuid4(),
            line=line,
            locator=f"line:{line}",
            fingerprint=sha256(data).hexdigest(),
            status=status,
            reason=reason,
        )

    try:
        lines = io.StringIO(body.decode("utf-8"), newline="").readlines()
    except UnicodeDecodeError:
        return [raw(1, body, "error", "encoding")]
    if not lines or lines[0].rstrip("\r\n") != HEADER:
        return [raw(1, body, "error", "header")]
    rows = [raw(1, lines[0].encode(), "header")]
    reader = csv.reader(lines, strict=True)
    next(reader)
    while reader.line_num < len(lines):
        start = reader.line_num
        try:
            values = next(reader)
        except csv.Error:
            rows.append(
                raw(start + 1, "".join(lines[start:]).encode(), "error", "truncated")
            )
            break
        record = "".join(lines[start : reader.line_num])
        if len(values) != len(HEADER.split(",")) or "\x00" in record:
            rows.append(raw(start + 1, record.encode(), "error", "truncated"))
            continue
        fields = dict(zip(HEADER.split(","), values, strict=True))
        row = raw(start + 1, record.encode(), "candidate").model_copy(
            update={"locator": fields["locator"], "group_ref": fields["group_ref"]}
        )
        rows.append(_parse_row(db, scope, revision, fields, row))
    return rows


def _native(row: Row) -> tuple | None:
    data = row.data
    if not data.external_id:
        return None
    namespace = "fill" if data.kind in ("buy", "sell") else data.kind
    return namespace, data.external_id, data.details.component


def _economics(row: Row) -> tuple:
    data = row.data
    details = data.details
    # Only identity fields split a bucket; other payload changes still need review.
    match details:
        case Control():
            identity = (details.dimension, details.basis, details.tranche)
        case Award():
            identity = (details.plan, details.grant, details.tranche, details.action)
        case Settlement():
            identity = (details.execution_ref,)
        case Reinvestment():
            identity = (details.distribution_ref,)
        case Exchange():
            identity = (details.received_currency, details.received)
        case _:
            identity = ()
    return (
        data.kind,
        data.effective_date,
        data.settlement_date,
        row.instrument_id,
        data.quantity,
        data.currency,
        data.gross,
        data.fee,
        details.reference,
        identity,
    )


def _same(a: Row, b: Row) -> bool:
    return _economics(a) == _economics(b) and a.data.details == b.data.details


def _match(
    rows: list[Row], prior: list[Row], cited: dict[str, Row], compare: bool
) -> list[Row]:
    # Only admitted origins participate. Never use corroborations as new capacity.
    native = {_native(r): r for r in prior if _native(r)}
    previous = defaultdict(list)
    for row in prior:
        previous[_economics(row)].append(row)
    current = defaultdict(list)
    conflicts = set()
    locators = Counter(r.locator for r in rows[1:])
    for row in rows:
        if row.status not in ("candidate", "control"):
            continue
        current[_economics(row)].append(row)
        key = _native(row)
        if key and not _same(row, native.setdefault(key, row)):
            conflicts.add(key)

    def decide(row: Row) -> Row:
        if row.status not in ("candidate", "control"):
            return row
        if compare:
            return row.quarantine("version_comparison")
        if locators[row.locator] != 1:
            return row.quarantine("duplicate_locator")
        key = _native(row)
        economics = _economics(row)
        old = previous[economics]
        original = cited.get(row.locator)
        if original and (not _same(row, original) or key != _native(original)):
            return row.quarantine("conflict")
        if key in conflicts:
            return row.quarantine("conflict")
        if original:
            match = original
        elif key:
            if any(not _native(prev) for prev in old):
                return row.quarantine("ambiguous")
            match = native[key]
            if match.id == row.id:
                return row
        elif old:
            if len(old) != 1 or len(current[economics]) != 1 or not _same(row, old[0]):
                return row.quarantine("ambiguous")
            match = old[0]
        elif any(_native(r) for r in current[economics]):
            return row.quarantine("ambiguous")
        else:
            return row
        return row.model_copy(
            update={"status": "corroboration", "match_id": match.match_id or match.id}
        )

    decisions = [decide(row) for row in rows]
    blocked = {r.group_ref for r in decisions if r.status == "quarantine"}
    # If a new origin is blocked, hold all groups depending on its corroborations.
    groups = {r.id: r.group_ref for r in decisions}
    dependents = defaultdict(set)
    for row in decisions:
        if row.match_id in groups:
            dependents[groups[row.match_id]].add(row.group_ref)
    pending = list(blocked)
    while pending:
        for group in dependents[pending.pop()] - blocked:
            blocked.add(group)
            pending.append(group)
    return [
        r.quarantine("blocked_group")
        if r.status in ("candidate", "control", "corroboration")
        and r.group_ref in blocked
        else r
        for r in decisions
    ]


_ROW_SQL = """SELECT r.id,r.line,r.locator,r.fingerprint,d.status,d.reason,d.group_ref,
                   d.instrument_id,d.match_id,d.data
            FROM row_decision d JOIN source_row r ON r.id=d.row_id"""


def _rows(db: DB, query: str, params: tuple) -> list[Row]:
    with db.cursor(row_factory=dict_row) as cursor:
        return [
            Row.model_validate_json(json.dumps(item, default=str))
            for item in cursor.execute(_ROW_SQL + query, params)
        ]


def _capture(db: DB, scope: ImportScope, digest: str, original: str | None) -> ID:
    fields = scope.model_dump() | {
        "digest": digest,
        "original": original,
        "period": scope.period.dates(),
    }
    document = db.execute(
        """INSERT INTO document (owner_id,account_id,digest,original_digest,
            source_ref,period,basis,zone,issued,observed,rights,retain_until)
        VALUES (%(owner_id)s,%(account_id)s,%(digest)s,%(original)s,%(source_ref)s,%(period)s,
            %(basis)s,%(zone)s,%(issued)s,%(observed)s,%(rights)s,%(retain_until)s)
        ON CONFLICT (owner_id,account_id,digest,original_digest,source_ref,period,basis,zone,issued,rights,retain_until)
        DO UPDATE SET digest=document.digest RETURNING id""",
        fields,
    ).fetchone()[0]
    return db.execute(
        """INSERT INTO capture (owner_id,document_id,parser_version,mapping_version)
        VALUES (%s,%s,%s,%s) ON CONFLICT (owner_id,document_id,parser_version,mapping_version)
        DO UPDATE SET document_id=capture.document_id RETURNING id""",
        (scope.owner_id, document, scope.parser_version, scope.mapping_version),
    ).fetchone()[0]


def _load(db: DB, preview_id: ID) -> Preview:
    with db.cursor(row_factory=dict_row) as cursor:
        item = cursor.execute(
            """SELECT p.id,p.owner_id,p.revision,p.capture_id,c.parser_version,
                c.mapping_version,b.account_id,b.digest,b.original_digest
            FROM import_preview p JOIN capture c ON c.id=p.capture_id
            JOIN document b ON b.id=c.document_id WHERE p.id=%s""",
            (preview_id,),
        ).fetchone()
    if not item:
        raise ValueError("unknown preview")
    return Preview(
        **item,
        rows=tuple(_rows(db, " WHERE d.preview_id=%s ORDER BY r.line", (preview_id,))),
    )


def preview(db: DB, file: Path, scope: ImportScope) -> Preview:
    scope = ImportScope.model_validate(scope)
    with db.transaction():
        owner = db.execute(
            """SELECT o.revision FROM owner o JOIN account a ON a.owner_id=o.id
            WHERE o.id=%s AND a.id=%s FOR UPDATE OF o""",
            (scope.owner_id, scope.account_id),
        ).fetchone()
        if not owner:
            raise ValueError("unknown owner or account")
        revision = owner[0]
        if (
            scope.retain_until
            and scope.retain_until < db.execute("SELECT CURRENT_DATE").fetchone()[0]
        ):
            raise ValueError("expired evidence")
        body = file.read_bytes()
        original_bytes = scope.original.read_bytes() if scope.original else None
        if original_bytes is not None and (
            not original_bytes or original_bytes == body
        ):
            raise ValueError("a distinct nonempty original is required")
        digest = evidence.store(db, body, scope.retain_until)
        original = (
            evidence.store(db, original_bytes, scope.retain_until)
            if original_bytes
            else None
        )
        capture = _capture(db, scope, digest, original)
        prior = db.execute(
            """SELECT p.id FROM import_preview p LEFT JOIN import_approval a ON a.preview_id=p.id
            WHERE p.capture_id=%s AND (p.revision=%s OR a.id IS NOT NULL)""",
            (capture, revision),
        ).fetchone()
        if prior:
            return _load(db, prior[0])
        rows = _parse(db, body, scope, revision)
        for i, row in enumerate(rows):
            stored = db.execute(
                """INSERT INTO source_row (id,owner_id,capture_id,line,locator,fingerprint)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (owner_id,capture_id,line)
                DO UPDATE SET line=source_row.line RETURNING id""",
                (
                    row.id,
                    scope.owner_id,
                    capture,
                    row.line,
                    row.locator,
                    row.fingerprint,
                ),
            ).fetchone()[0]
            rows[i] = row.model_copy(update={"id": stored})
        accepted = """ JOIN import_approval a ON a.preview_id=d.preview_id
            JOIN capture c ON c.id=r.capture_id JOIN document b ON b.id=c.document_id
            WHERE b.owner_id=%s AND b.account_id=%s"""
        origins = _rows(
            db,
            accepted
            + """ AND d.status IN ('candidate','control')
                AND (b.period && %s OR d.data->>'external_id' IS NOT NULL)""",
            (scope.owner_id, scope.account_id, scope.period.dates()),
        )
        cited = {}
        if original:
            cited = {
                row.locator: row
                for row in _rows(
                    db,
                    accepted
                    + """ AND d.status IN ('candidate','control','corroboration')
                        AND b.original_digest=%s""",
                    (scope.owner_id, scope.account_id, original),
                )
            }
        compare = db.execute(
            """SELECT 1 FROM capture c JOIN document b ON b.id=c.document_id
            WHERE b.owner_id=%s AND b.account_id=%s AND b.digest=%s AND
            (c.parser_version,c.mapping_version)<>(%s,%s) LIMIT 1""",
            (
                scope.owner_id,
                scope.account_id,
                digest,
                scope.parser_version,
                scope.mapping_version,
            ),
        ).fetchone()
        preview_id = db.execute(
            """INSERT INTO import_preview(owner_id,capture_id,revision)
            VALUES (%s,%s,%s) RETURNING id""",
            (scope.owner_id, capture, revision),
        ).fetchone()[0]
        for row in _match(rows, origins, cited, bool(compare)):
            db.execute(
                """INSERT INTO row_decision (owner_id,preview_id,row_id,status,reason,
                instrument_id,match_id,group_ref,data) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    scope.owner_id,
                    preview_id,
                    row.id,
                    row.status,
                    row.reason,
                    row.instrument_id,
                    row.match_id,
                    row.group_ref,
                    Jsonb(row.data.model_dump(mode="json")) if row.data else None,
                ),
            )
        return _load(db, preview_id)


def approve(db: DB, preview_id: ID, revision: int) -> Batch:
    """A retry returns the same approval even after the posting fence has advanced."""
    with db.transaction():
        p = _load(db, preview_id)
        if revision != p.revision:
            raise ValueError("stale preview revision")
        if any(row.status == "error" for row in p.rows):
            raise ValueError("rejected document")
        db.execute("SELECT id FROM owner WHERE id=%s FOR UPDATE", (p.owner_id,))
        approval = db.execute(
            "SELECT id,revision FROM import_approval WHERE preview_id=%s", (p.id,)
        ).fetchone()
        if not approval:
            evidence.verify(db, p.digest)
            if p.original_digest:
                evidence.verify(db, p.original_digest)
            with next_revision(db, p.owner_id, revision) as new_revision:
                approval = db.execute(
                    """INSERT INTO import_approval(owner_id,preview_id,revision)
                    VALUES (%s,%s,%s) RETURNING id,revision""",
                    (p.owner_id, p.id, new_revision),
                ).fetchone()
        groups = defaultdict(list)
        for row in p.rows:
            if row.status == "candidate":
                groups[row.group_ref].append(row)
        return Batch(
            **p.model_dump(exclude={"rows", "id", "revision"}),
            preview_id=p.id,
            id=approval[0],
            revision=approval[1],
            groups=tuple(
                CandidateGroup(group_ref=ref, rows=tuple(rows))
                for ref, rows in groups.items()
            ),
            controls=tuple(row for row in p.rows if row.status == "control"),
            quarantines=tuple(row for row in p.rows if row.status == "quarantine"),
            corroborations=tuple(
                row for row in p.rows if row.status == "corroboration"
            ),
        )
