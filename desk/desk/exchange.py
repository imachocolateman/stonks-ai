"""Owner-initiated, actuals-only file handoff. No receiver or tax engine."""

import ctypes
import json
import os
import re
import stat
import sys
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    WithJsonSchema,
)

from desk import evidence
from desk.awards import Restriction, tranche_states
from desk.db import DB, ID
from desk.imports import Adjustment, Award, Currency, Exchange, Fill, Income, Split
from desk.journal import Book, Commodity, Event, reinvestments, replay, resolve_event
from desk.lots import Inventory, Lot, Sale, UnresolvedPool, inventory
from desk.reconcile import Reason, State
from desk.reports import Report
from desk.valuation import _Observations, _policies

SYDNEY = ZoneInfo("Australia/Sydney")
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Year = Annotated[str, Field(pattern="^[0-9]{4}-[0-9]{2}$")]
Number = Annotated[
    Decimal,
    Field(allow_inf_nan=False, max_digits=80, decimal_places=36),
    PlainSerializer(lambda d: format(d, "f"), return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": r"^-?[0-9]+(\.[0-9]+)?$"}),
]


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("expected UTC instant")
    return value


Instant = Annotated[
    datetime,
    AfterValidator(_utc),
    WithJsonSchema({"type": "string", "format": "date-time", "pattern": "Z$"}),
]
Ownership = Literal[
    "included", "mirror", "excluded", "unverified", "missing_scope", "missing_coverage"
]
BasisReason = Literal[
    "selection_missing",
    "ess_basis_unknown",
    "opening_basis_unknown",
    "aud_basis_unknown",
]
Gap = (
    Reason
    | BasisReason
    | Literal[
        "partial_year",
        "boundary_uncertain",
        "dated_fx_missing",
        "history_unproven",
        "pending_adjustment",
        "compensation_value_missing",
        "quarantine",
        "owner_excluded",
        "no_verified_assets",
        "mirror",
        "excluded",
        "unverified",
        "missing_scope",
        "missing_coverage",
        "residency_unknown",
        "original_not_supplied",
        "ess_review",
        "coverage_unproven",
        "transfer_context_missing",
        "transfer_dependency",
        "classification_review",
        "no_fy_activity",
        "fx_source_unavailable",
    ]
)


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        json_schema_serialization_defaults_required=True,
        serialize_by_alias=True,
    )


class Account(_Record):
    id: ID
    ownership: Ownership
    quantity: State
    cash: State
    history: State
    basis: State
    award: State
    gaps: tuple[Gap, ...]


class File(_Record):
    name: Literal["actuals.json", "review.html"] | Digest
    size: int = Field(ge=0)
    sha256: Digest


class _Header(_Record):
    schema_version: Literal["desk.evidence/1"] = Field(alias="schema")
    owner_ref: ID
    fy: Year
    revision: int = Field(ge=0)
    as_of: Instant
    known_at: Instant
    policy_version: int | None
    report_digest: Digest


class Manifest(_Header):
    ownership: tuple[Account, ...]
    residency: Literal["au_resident", "non_resident", "unknown"]
    coverage: Literal["partial", "unavailable"]
    inventory_at: Instant
    gaps: tuple[Gap, ...]
    files: tuple[File, ...]
    content_id: Digest


class Source(_Record):
    id: ID
    account_id: ID
    digest: Digest
    original: Digest | None
    locator: str = Field(
        pattern=r"^(line:[1-9][0-9]*|(page|line):[1-9][0-9]*/item:[1-9][0-9]*)$"
    )
    available: bool
    copy_approved: bool


class Leg(_Record):
    commodity: Commodity
    compartment: Literal[
        "units",
        "settled",
        "unsettled",
        "transit",
        "award_memo",
        "award_control",
        "compensation",
        "compensation_value",
        "memo",
        "opening_equity",
        "external_capital",
        "expense",
        "market",
        "transformation",
        "income",
        "withholding",
        "drp_clearing",
        "basis_adjustment",
        "classification",
        "fx_clearing",
    ]
    delta: Number


class Employee(_Record):
    plan_ref: Digest
    grant_ref: Digest
    tranche_ref: Digest
    action: Literal[
        "allocation", "vest", "release", "delivery", "lapse", "withholding", "clearance"
    ]
    restriction: Restriction
    expiry: date | None
    ess_ref: Digest | None


class Conversion(_Record):
    received_currency: Currency
    received: Number
    rate: Number
    fee_included: bool
    spread: Number | None


class Annual(_Record):
    start: date
    end: date
    component: Literal["return_of_capital", "unclassified"] | None
    component_ref: Digest | None
    authority_ref: Digest


class Rate(_Record):
    aud_per_unit: Number
    effective_at: Instant
    source_id: ID
    digest: Digest
    available: bool


class Actual(_Record):
    logical_id: ID
    id: ID
    version: int = Field(ge=1)
    revision: int = Field(ge=1)
    supersedes: ID | None
    account_id: ID
    instrument_id: ID | None
    group: Literal[
        "fy", "prior_context", "annual_context", "boundary_context", "origin_context"
    ]
    kind: Literal[
        "buy",
        "sell",
        "deposit",
        "withdrawal",
        "fee",
        "opening_cash",
        "opening_units",
        "settlement",
        "fx",
        "dividend",
        "distribution",
        "interest",
        "drp",
        "split",
        "basis_adjustment",
        "classification",
        "transfer",
        "award",
    ]
    effective_date: date
    zone: str = Field(pattern=r"^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$")
    executed_at: Instant | None
    offset_seconds: int | None
    sequence: int | None
    settlement_date: date | None
    entitlement: date | None
    payment: date | None
    quantity: Number | None
    price: Number | None
    multiplier: Number | None
    currency: Currency | None
    gross: Number | None
    fee: Number | None
    withheld: Number | None
    franking: Number | None
    transaction_fx: Conversion | None
    reporting_fx: Rate | None
    gross_aud: Number | None
    aud_reason: Literal["dated_fx_missing", "no_cash_dimension"] | None
    linked_id: ID | None
    split_ratio: tuple[Number, Number] | None
    annual: Annual | None
    award: Employee | None
    legs: tuple[Leg, ...] = Field(min_length=2)
    sources: tuple[ID, ...] = Field(min_length=1)
    current_source: ID
    flags: tuple[Gap, ...]


class Parcel(Lot, _Record):
    original_units: Number
    units: Number | None
    consideration: Number | None
    fee: Number | None
    native_cost: Number | None
    basis_aud: Number | None
    basis_reason: BasisReason | None


class Disposal(Sale, _Record):
    units: Number
    gross: Number
    fee: Number
    proceeds: Number
    native_cost: Number | None
    basis_aud: Number | None
    basis_reason: BasisReason | None


class Pool(UnresolvedPool, _Record):
    units: Number


class Control(_Record):
    currency: Currency
    settled: Number
    unsettled: Number
    income: Number
    withheld: Number
    expenses: Number


class Actuals(_Header):
    accounts: tuple[ID, ...]
    instruments: tuple[ID, ...]
    events: tuple[Actual, ...]
    lots: tuple[Parcel, ...]
    transit: tuple[Parcel, ...]
    sales: tuple[Disposal, ...]
    unresolved: tuple[Pool, ...]
    sources: tuple[Source, ...]
    controls: tuple[Control, ...]
    tax_estimate: None


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _encode(model: _Record) -> bytes:
    return _canonical(model.model_dump(mode="json"))


def _decode[T: _Record](cls: type[T], raw: bytes) -> T:
    model = cls.model_validate_json(raw)
    # Exact round trip rejects duplicate keys, numeric decimals, noncanonical
    # instants and any coercion, even if someone recomputes the checksums.
    if _encode(model) != raw:
        raise ValueError("noncanonical document")
    return model


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _year(fy: str) -> tuple[date, date]:
    if (
        not isinstance(fy, str)
        or not re.fullmatch("[0-9]{4}-[0-9]{2}", fy)
        or (int(fy[:4]) + 1) % 100 != int(fy[-2:])
    ):
        raise ValueError("invalid Australian financial year")
    return date(int(fy[:4]), 7, 1), date(int(fy[:4]) + 1, 7, 1)


def _closing(end: date, as_of: datetime) -> datetime:
    # T4 includes instants exactly at the cut. Midnight starts the next FY.
    return min(as_of, datetime.combine(end, time.min, SYDNEY).astimezone(UTC))


def _group(
    day: date, earliest: datetime, last_possible: datetime, start: date, end: date
) -> str | None:
    local = start <= day < end
    first = earliest.astimezone(SYDNEY).date()
    last = last_possible.astimezone(SYDNEY).date()
    if local and start <= first <= last < end:
        return "fy"
    if local or (first < end and last >= start):
        return "boundary_context"
    return None


def _controls(events: tuple[Actual, ...]) -> tuple[Control, ...]:
    totals = defaultdict(lambda: defaultdict(Decimal))
    for event in events:
        if event.group != "fy" or "transfer_unmatched" in event.flags:
            continue
        for leg in event.legs:
            if isinstance(leg.commodity, str) and leg.compartment in (
                "settled",
                "unsettled",
                "income",
                "withholding",
                "expense",
            ):
                totals[leg.commodity][leg.compartment] += leg.delta
    return tuple(
        Control(
            currency=c,
            settled=v["settled"],
            unsettled=v["unsettled"],
            income=-v["income"],
            withheld=v["withholding"],
            expenses=v["expense"],
        )
        for c, v in sorted(totals.items())
    )


def _at_close(db: DB, book: Book, end: date) -> Book:
    midnight = datetime.combine(end, time.min, SYDNEY).astimezone(UTC)
    if book.cut.as_of < midnight:
        return book
    close = replay(db, book.cut.model_copy(update={"as_of": midnight}))
    # A whole-day fact becomes visible at midnight, but a timed fill at
    # precisely that instant belongs to the following year.
    return close.model_copy(
        update={
            "events": tuple(e for e in close.events if e.instant != midnight),
            "origins": tuple(e for e in close.origins if e.instant != midnight),
        }
    )


def _select(
    book: Book, close: Book, start: date, end: date
) -> tuple[dict[ID, str], dict[ID, ID], Inventory]:
    positions = inventory(close)
    full = inventory(book) if book is not close else positions
    history = list(book.events + book.origins)
    groups = {
        e.logical_id: g
        for e in book.events
        if e.data.kind != "classification"
        and (
            g := _group(
                e.data.effective_date,
                e.earliest,
                e.instant or e.visible_at - timedelta.resolution,
                start,
                end,
            )
        )
    }
    links = {e.logical_id: e.execution_id for e in history if e.execution_id}
    links.update(
        {
            drp.logical_id: origin
            for origin, drp in reinvestments(list(book.origins)).items()
        }
    )
    for payment in full.income:
        if payment.drp_id:
            links[payment.drp_id] = payment.id
        for annual in payment.classifications:
            links[annual.logical_id] = payment.id
            if payment.id in groups:
                groups[annual.logical_id] = "annual_context"
    for t in book.transfer_links:
        links[t.outgoing_id] = t.incoming_id
        links[t.incoming_id] = t.outgoing_id
    incoming = {t.incoming_id for t in book.transfer_links}
    origins = [
        e
        for e in history
        if e.data.kind in ("opening_units", "buy", "drp")
        or (e.data.kind == "award" and e.data.details.action == "delivery")
        or (e.logical_id in incoming and e.data.quantity is not None)
    ]
    for event in history:
        if event.data.kind == "basis_adjustment":
            links[event.logical_id] = resolve_event(
                origins, event, event.data.details.allocation_ref
            ).logical_id
    sales = tuple(s for s in positions.sales if s.id in groups)
    lots = tuple(p for p in positions.lots if p.units != 0 or groups.keys() & p.lineage)
    selected = set(groups)
    for p in (*lots, *positions.transit, *sales):
        selected.update(p.lineage)
    for pool in positions.unresolved:
        selected.update(pool.sale_ids)
        selected.update(pool.lot_ids)
    # Follow only cited context, not unrelated upstream account activity.
    for tranche in tranche_states(close.events + close.origins):
        if tranche.account_id in close.cut.scope or selected.intersection(
            tranche.delivery_ids
        ):
            selected.update(e.logical_id for e in tranche.events)
    available = {e.logical_id for e in close.events + close.origins}
    pending = list(selected)
    while pending:
        target = links.get(pending.pop())
        if target in available and target not in selected:
            selected.add(target)
            pending.append(target)
    for e in history:
        if e.logical_id in selected:
            groups.setdefault(
                e.logical_id,
                "prior_context" if e.account_id in book.cut.scope else "origin_context",
            )
    return groups, links, positions.model_copy(update={"lots": lots, "sales": sales})


def _available(db: DB, digest: str) -> bool:
    try:
        evidence.verify(db, digest)
    except (ValueError, OSError):
        return False
    return True


def _sources(
    db: DB, report: Report, events: list[Event], include: tuple[str, ...]
) -> dict[ID, Source]:
    ids = {i for e in events for i in e.evidence}
    rows = db.execute(
        """SELECT r.id,d.account_id,d.digest,d.original_digest,r.locator
        FROM source_row r JOIN capture c ON c.id=r.capture_id JOIN document d ON d.id=c.document_id
        WHERE d.owner_id=%s AND r.id=ANY(%s) ORDER BY r.id""",
        (report.owner_id, list(ids)),
    ).fetchall()
    status = {d: _available(db, d) for d in {v for row in rows for v in row[2:4] if v}}
    sources = {
        i: Source(
            id=i,
            account_id=a,
            digest=d,
            original=o,
            locator=loc,
            available=status[d] and (o is None or status[o]),
            copy_approved=o in include,
        )
        for i, a, d, o, loc in rows
    }
    if sources.keys() != ids:
        raise ValueError("unresolved journal evidence")
    if include:
        if not all(
            isinstance(item, str) and re.fullmatch(r"[a-f0-9]{64}", item)
            for item in include
        ):
            raise ValueError("expected individual original digests")
        requested = set(include)
        # An approval covers whole original bytes. Reject even another
        # capture of the same file if it contains unexported rows.
        if (
            len(requested) != len(include)
            or requested
            != {s.original for s in sources.values() if s.copy_approved and s.available}
            or db.execute(
                """
            SELECT 1 FROM document d LEFT JOIN capture c ON c.document_id=d.id
            LEFT JOIN source_row r ON r.capture_id=c.id
            WHERE d.digest=ANY(%s) OR (d.original_digest=ANY(%s) AND
                (d.owner_id<>%s OR NOT d.account_id=ANY(%s) OR r.id IS NULL OR (r.line>1 AND NOT r.id=ANY(%s)))) LIMIT 1""",
                (
                    list(include),
                    list(include),
                    report.owner_id,
                    list(report.cut.scope),
                    list(ids),
                ),
            ).fetchone()
        ):
            raise ValueError("original is not eligible for this handoff")
    return sources


def _actual(
    event: Event,
    group: str,
    linked: ID | None,
    multiplier: Decimal | None,
    rate: Rate | None,
    sources: dict[ID, Source],
    flags: set[str],
    owner: ID,
) -> Actual:
    def opaque(*parts: str) -> str:
        return _digest(_canonical([str(owner), *parts]))

    data = event.data
    d = data.details
    award = annual = exchange = None
    if isinstance(d, Award):
        award = Employee(
            plan_ref=opaque(d.plan),
            grant_ref=opaque(d.plan, d.grant),
            tranche_ref=opaque(d.plan, d.grant, d.tranche),
            action=d.action,
            restriction=d.restriction,
            expiry=d.expiry,
            ess_ref=opaque(d.ess_ref) if d.ess_ref else None,
        )
        flags.add("ess_review")
    if data.kind == "distribution":
        flags.add("classification_review")
    if isinstance(d, Adjustment):
        annual = Annual(
            start=d.period.start,
            end=d.period.end,
            component=(
                "return_of_capital"
                if d.component == "return_of_capital"
                else "unclassified"
                if d.component
                else None
            ),
            component_ref=opaque(d.component) if d.component else None,
            authority_ref=opaque(d.authority),
        )
        flags.add("classification_review")
    if isinstance(d, Exchange):
        exchange = Conversion(
            received_currency=d.received_currency,
            received=d.received,
            rate=d.rate,
            fee_included=d.fee_included,
            spread=d.spread,
        )
    if group == "boundary_context":
        flags.add("boundary_uncertain")
    if data.kind == "transfer" and not linked:
        flags.add("transfer_context_missing")
    if any(not sources[i].available for i in event.evidence):
        flags.add("evidence_unavailable")
    if any(not sources[i].original for i in event.evidence):
        flags.add("original_not_supplied")
    if rate and not rate.available:
        flags.add("fx_source_unavailable")
    gross_aud = (
        data.gross
        if data.currency == "AUD"
        else data.gross * rate.aud_per_unit
        if rate
        else None
    )
    reason = None
    if data.gross is None:
        reason = "no_cash_dimension"
    elif gross_aud is None:
        reason = "dated_fx_missing"
        flags.add(reason)
    return Actual(
        logical_id=event.logical_id,
        id=event.id,
        version=event.version,
        revision=event.revision,
        supersedes=event.predecessor,
        account_id=event.account_id,
        instrument_id=event.instrument_id,
        kind=data.kind,
        group=group,
        effective_date=data.effective_date,
        zone=event.zone,
        executed_at=event.instant,
        offset_seconds=int(d.executed_at.utcoffset().total_seconds())
        if event.instant
        else None,
        sequence=d.sequence,
        settlement_date=data.settlement_date,
        entitlement=d.entitlement if isinstance(d, Income) else None,
        payment=d.payment if isinstance(d, Income) else None,
        quantity=data.quantity,
        price=d.price if isinstance(d, Fill) else None,
        multiplier=multiplier,
        currency=data.currency,
        gross=data.gross,
        fee=data.fee,
        withheld=d.withheld if isinstance(d, Income) else None,
        franking=d.franking if isinstance(d, Income) else None,
        transaction_fx=exchange,
        reporting_fx=rate,
        gross_aud=gross_aud,
        aud_reason=reason,
        linked_id=linked,
        split_ratio=(d.numerator, d.denominator) if isinstance(d, Split) else None,
        annual=annual,
        award=award,
        legs=tuple(Leg(**p.model_dump()) for p in event.postings),
        sources=event.evidence,
        current_source=event.amendment_id or event.logical_id,
        flags=tuple(sorted(flags)),
    )


def _reporting_rates(
    db: DB, report: Report, book: Book, events: list[Event]
) -> dict[ID, Rate]:
    if not report.mandate:
        return {}
    usd = {e.logical_id: e for e in events if e.data.currency == "USD"}
    marks = {
        item.event_id: item.observation.mark
        for item in report.mandate.event_fx
        if item.event_id in usd
    }
    # T9 pins only scorecard inputs. For the remaining actuals use the same
    # knowledge cut and validity policy, even without a verified closing balance.
    if missing := usd.keys() - marks.keys():
        _, caps, _ = _policies(
            db, report.owner_id, book, report.valuation.reconciliation
        )
        observations = _Observations(db, report.owner_id, report.cut, caps)
        for event_id in missing:
            event = usd[event_id]
            account = event.account_id if event.account_id in caps else None
            mark, _ = observations.fx("USD", account, event.visible_at)
            if mark:
                marks[event_id] = mark
    return {
        event_id: Rate(
            aud_per_unit=m.aud_per_unit,
            effective_at=m.effective_at.astimezone(UTC),
            source_id=m.id,
            digest=m.digest,
            available=_available(db, m.digest),
        )
        for event_id, m in marks.items()
    }


def _build(
    db: DB, report: Report, fy: str, include: tuple[str, ...]
) -> tuple[Actuals, tuple[Account, ...], tuple[Gap, ...]]:
    start, end = _year(fy)
    payload = report.model_dump(mode="json", exclude={"digest"})
    if (
        _digest(_canonical(payload)) != report.digest
        or not db.execute(
            """SELECT 1 FROM report_snapshot r JOIN owner o ON o.id=r.owner_id
        WHERE r.owner_id=%s AND r.digest=%s FOR SHARE OF o""",
            (report.owner_id, report.digest),
        ).fetchone()
    ):
        raise ValueError("not a pinned report")
    book = replay(db, report.cut)
    if book.digest != report.book_digest:
        raise ValueError("journal does not match report")
    close = _at_close(db, book, end)
    groups, links, positions = _select(book, close, start, end)
    events = [e for e in book.events + book.origins if e.logical_id in groups]
    sources = _sources(db, report, events, include)
    instruments = dict(
        db.execute(
            "SELECT id,multiplier FROM instrument WHERE owner_id=%s AND id=ANY(%s)",
            (
                report.owner_id,
                list({e.instrument_id for e in events if e.instrument_id}),
            ),
        )
    )
    rates = _reporting_rates(db, report, book, events)
    flags = defaultdict(set)
    for g in (*close.gaps, *book.gaps):
        flags[g.logical_id].add(g.reason)
    for p in (*positions.lots, *positions.transit, *positions.sales):
        if p.basis_reason:
            flags[p.id].add(p.basis_reason)
    rows = tuple(
        _actual(
            e,
            groups[e.logical_id],
            links.get(e.logical_id) if links.get(e.logical_id) in groups else None,
            instruments.get(e.instrument_id),
            rates.get(e.logical_id),
            sources,
            flags[e.logical_id],
            report.owner_id,
        )
        for e in events
    )
    accounts = tuple(
        Account(
            id=s.account_id,
            ownership=s.ownership,
            quantity=s.quantity,
            cash=s.cash,
            history=s.history,
            basis=s.basis,
            award=s.award,
            gaps=s.reasons,
        )
        for s in report.valuation.reconciliation.statuses
    )
    gaps = (
        {g for a in accounts for g in a.gaps}
        | {g.reason for g in close.gaps}
        | {g for e in rows for g in e.flags}
    )
    gaps.add("coverage_unproven")  # A closing statement is not a complete FY stream.
    if report.cut.as_of.astimezone(SYDNEY).date() < end:
        gaps.add("partial_year")
    if not report.mandate or report.mandate.residency == "unknown":
        gaps.add("residency_unknown")
    if "fy" not in groups.values():
        gaps.add("no_fy_activity")
    actuals = Actuals(
        schema="desk.evidence/1",
        owner_ref=report.owner_id,
        fy=fy,
        revision=report.cut.known_revision,
        as_of=report.cut.as_of,
        known_at=report.known_at,
        policy_version=report.policy_version,
        report_digest=report.digest,
        accounts=report.cut.scope,
        instruments=tuple(sorted(instruments)),
        events=rows,
        lots=tuple(Parcel(**p.model_dump()) for p in positions.lots),
        transit=tuple(
            Parcel(**p.model_dump())
            for p in positions.transit
            if p.account_id in report.cut.scope
        ),
        sales=tuple(Disposal(**s.model_dump()) for s in positions.sales),
        unresolved=tuple(Pool(**p.model_dump()) for p in positions.unresolved),
        sources=tuple(sources.values()),
        controls=_controls(rows),
        tax_estimate=None,
    )
    return actuals, accounts, tuple(sorted(gaps))


def _unique(items):
    values = tuple(items)
    if len(values) != len(set(values)):
        raise ValueError("duplicate identity")
    return set(values)


def _check_time(
    e: Actual, linked: Actual | None, m: Manifest, start: date, end: date
) -> None:
    try:
        zone = ZoneInfo(e.zone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("unknown source zone") from exc
    if e.executed_at:
        if (
            e.price is None
            or e.offset_seconds is None
            or abs(e.offset_seconds) >= 86400
            or e.executed_at.astimezone(zone).date() != e.effective_date
        ):
            raise ValueError("invalid execution time")
        first = last = visible = e.executed_at
    else:
        if e.offset_seconds is not None:
            raise ValueError("offset without execution")
        first = datetime.combine(e.effective_date, time.min, zone).astimezone(UTC)
        visible = datetime.combine(
            e.effective_date + timedelta(days=1), time.min, zone
        ).astimezone(UTC)
        last = visible - timedelta.resolution
    if visible > m.as_of or (e.reporting_fx and e.reporting_fx.effective_at > visible):
        raise ValueError("actual or reporting rate after cut")
    if e.kind == "classification":
        if not linked or linked.group not in ("fy", "boundary_context"):
            raise ValueError("invalid scope for classified payment")
        expected = "annual_context"
    elif e.account_id not in {s.id for s in m.ownership}:
        expected = "origin_context"
    else:
        expected = _group(e.effective_date, first, last, start, end)
        if expected is None and e.effective_date < start:
            expected = "prior_context"
    if e.group != expected or (expected == "boundary_context") != (
        "boundary_uncertain" in e.flags
    ):
        raise ValueError("invalid scope")


def _check_compartments(row: Actual) -> None:
    # Amounts alone cannot tell a settlement from a second capital flow.
    pairs = [
        (a.compartment, b.compartment) for a, b in zip(row.legs[::2], row.legs[1::2])
    ]
    match row.kind:
        case "deposit" | "withdrawal":
            expected = [("settled", "external_capital")]
        case "fee":
            expected = [("settled", "expense")]
        case "opening_cash" | "opening_units":
            expected = [
                ("settled" if row.kind == "opening_cash" else "units", "opening_equity")
            ]
        case "award":
            if row.award.action == "delivery":
                expected = [("units", "compensation")]
                if row.gross is not None:
                    expected.append(("compensation_value", "memo"))
            else:
                expected = [("award_memo", "award_control")]
        case "settlement":
            expected = [("settled", "unsettled")]
        case "transfer":
            expected = [("units" if row.quantity is not None else "settled", "transit")]
        case "basis_adjustment" | "classification":
            expected = [(row.kind, "memo")]
        case "split":
            expected = [("units", "transformation")]
        case "dividend" | "distribution" | "interest":
            cash = (
                "drp_clearing"
                if pairs[0][0] == "drp_clearing" and row.kind != "interest"
                else "settled"
            )
            expected = [(cash, "income"), (cash, "withholding")]
            if cash == "drp_clearing" and len(pairs) == 3:
                expected.append(("settled", cash))
        case "fx":
            expected = [("settled", "fx_clearing")] * 2
            if row.fee:
                expected.append(("settled", "expense"))
        case "buy" | "sell" | "drp":
            cash = "unsettled"
            if row.kind == "drp":
                cash = (
                    "drp_clearing" if ("drp_clearing", "market") in pairs else "settled"
                )
            expected = [("units", "market"), (cash, "market")]
            if row.fee:
                expected.append((cash, "expense"))
    if pairs != expected:
        raise ValueError("unexpected posting compartments")


def _check_event(
    row: Actual, events: dict[ID, Actual], sources: dict[ID, Source], revision: int
) -> None:
    if (
        row.logical_id not in row.sources
        or row.current_source not in row.sources
        or row.revision > revision
        or row.version > len(row.sources)
        or (row.version == 1) != (row.supersedes is None)
        or (row.version == 1) != (row.current_source == row.logical_id)
        or not _unique(row.sources) <= sources.keys()
        or any(sources[i].account_id != row.account_id for i in row.sources)
        or (
            any(not sources[i].available for i in row.sources)
            and "evidence_unavailable" not in row.flags
        )
    ):
        raise ValueError("invalid version or evidence")
    if (
        (row.kind == "award") != (row.award is not None)
        or (row.kind == "fx") != (row.transaction_fx is not None)
        or (row.kind == "split") != (row.split_ratio is not None)
        or (row.kind in ("basis_adjustment", "classification"))
        != (row.annual is not None)
        or (row.kind in ("buy", "sell")) != (row.price is not None)
        or (row.kind in ("distribution", "dividend", "interest"))
        != (row.withheld is not None)
        or (row.currency is None) != (row.gross is None)
        or (row.instrument_id is None) != (row.multiplier is None)
    ):
        raise ValueError("invalid actual dimensions")
    if (
        (row.withheld is not None and not 0 <= row.withheld <= row.gross)
        or (row.franking is not None and row.franking < 0)
        or (row.fee is not None and row.fee < 0)
        or (row.multiplier is not None and row.multiplier <= 0)
        or (row.kind in ("buy", "drp") and not row.gross < 0 < row.quantity)
        or (row.kind == "sell" and not row.quantity < 0 < row.gross)
        or (row.kind in ("fee", "withdrawal", "fx") and row.gross >= 0)
        or (row.kind == "deposit" and row.gross <= 0)
        or (row.kind in ("award", "opening_units") and row.quantity <= 0)
        or (row.kind == "award" and row.gross is not None and row.gross <= 0)
    ):
        raise ValueError("invalid movement amount")
    _check_compartments(row)
    linked = events.get(row.linked_id)
    required = {
        "classification": ("dividend", "interest", "distribution"),
        "basis_adjustment": ("opening_units", "buy", "drp", "transfer", "award"),
        "drp": ("distribution", "dividend"),
        "settlement": ("buy", "sell"),
    }
    if (
        row.kind == "transfer"
        and not linked
        and "transfer_context_missing" not in row.flags
    ):
        raise ValueError("missing transfer context")
    if row.kind in required and (
        not linked
        or linked.kind not in required[row.kind]
        or linked.account_id != row.account_id
        or (row.kind != "settlement" and row.instrument_id != linked.instrument_id)
    ):
        raise ValueError("unresolved event relationship")
    if (
        row.linked_id
        and row.kind not in required
        and (
            row.kind != "transfer"
            or not linked
            or linked.linked_id != row.logical_id
            or linked.account_id == row.account_id
            or linked.instrument_id != row.instrument_id
            or linked.currency != row.currency
            or (linked.quantity or linked.gross) != -(row.quantity or row.gross)
        )
    ):
        raise ValueError("invalid transfer pair")
    if row.kind in ("drp", "classification") and row.currency != linked.currency:
        raise ValueError("currency mismatch")
    if row.kind == "classification" and row.annual.component_ref is None:
        raise ValueError("unidentified component")
    if row.kind == "settlement" and (
        row.gross != linked.gross - linked.fee
        or row.currency != linked.currency
        or row.effective_date < linked.effective_date
        or linked.settlement_date not in (None, row.effective_date)
        or row.instrument_id not in (None, linked.instrument_id)
    ):
        raise ValueError("invalid settlement")
    if (
        row.annual
        and not row.annual.start
        <= (
            linked.effective_date
            if row.kind == "classification"
            else row.effective_date
        )
        < row.annual.end
    ):
        raise ValueError("outside cited period")
    rate = row.reporting_fx
    if rate and (row.currency != "USD" or rate.aud_per_unit <= 0):
        raise ValueError("invalid reporting rate")
    aud = (
        row.gross
        if row.currency == "AUD"
        else row.gross * rate.aud_per_unit
        if rate
        else None
    )
    reason = (
        "no_cash_dimension"
        if row.gross is None
        else "dated_fx_missing"
        if aud is None
        else None
    )
    if (
        (rate and not rate.available and "fx_source_unavailable" not in row.flags)
        or (reason == "dated_fx_missing" and reason not in row.flags)
        or (aud, reason) != (row.gross_aud, row.aud_reason)
    ):
        raise ValueError("invalid AUD representation")
    if row.price is not None and (
        -row.quantity * row.price * row.multiplier != row.gross
        or row.price <= 0
        or row.fee is None
    ):
        raise ValueError("fill does not cross-foot")
    # Check the stored pairs, not just a net across unrelated commodities.
    if len(row.legs) % 2:
        raise ValueError("missing counterleg")
    for a, b in zip(row.legs[::2], row.legs[1::2]):
        if (
            a.commodity != b.commodity
            or a.delta != -b.delta
            or a.compartment == b.compartment
        ):
            raise ValueError("unbalanced legs")
    expected = [(row.instrument_id, row.quantity)] if row.quantity is not None else []
    if row.transaction_fx:
        fx = row.transaction_fx
        principal = row.gross + (row.fee if fx.fee_included else 0)
        if (
            fx.rate <= 0
            or fx.received <= 0
            or (fx.spread is not None and fx.spread < 0)
            or principal != -fx.rate * fx.received
            or row.currency == fx.received_currency
        ):
            raise ValueError("invalid conversion")
        expected.extend(
            [(row.currency, principal), (fx.received_currency, fx.received)]
        )
    elif row.gross is not None:
        expected.append((row.currency, row.gross))
    if row.fee:
        expected.append((row.currency, -row.fee))
    if row.withheld is not None:
        expected.append((row.currency, -row.withheld))
        if row.legs[0].compartment == "drp_clearing" and len(row.legs) > 4:
            residual = row.legs[-2]
            if (
                len(row.legs) != 6
                or residual.compartment != "settled"
                or row.legs[-1].compartment != "drp_clearing"
                or not 0 < residual.delta <= row.gross - row.withheld
            ):
                raise ValueError("invalid direct reinvestment residual")
            expected.append((row.currency, residual.delta))
    legs = [(p.commodity, p.delta) for p in row.legs[::2]]
    if row.kind == "split":
        if (
            len(legs) != 1
            or legs[0][0] != row.instrument_id
            or min(row.split_ratio) <= 0
        ):
            raise ValueError("invalid transformation")
    elif legs != expected:
        raise ValueError("native amounts do not cross-foot")


def _check(m: Manifest, a: Actuals) -> None:
    start, end = _year(m.fy)
    gaps = _unique(m.gaps)
    if (
        any(getattr(a, k) != getattr(m, k) for k in _Header.model_fields)
        or m.inventory_at != _closing(end, m.as_of)
        or tuple(s.id for s in m.ownership) != a.accounts
        or _unique(a.instruments)
        != {e.instrument_id for e in a.events if e.instrument_id}
        or _unique(s.id for s in a.sources) != {i for e in a.events for i in e.sources}
        or not {g for e in a.events for g in e.flags} <= gaps
        or not {g for s in m.ownership for g in s.gaps} <= gaps
        or "coverage_unproven" not in gaps
        or ("partial_year" in gaps) != (m.as_of.astimezone(SYDNEY).date() < end)
        or ("residency_unknown" in gaps) != (m.residency == "unknown")
        or ("no_fy_activity" in gaps) != (not any(e.group == "fy" for e in a.events))
        or a.controls != _controls(a.events)
    ):
        raise ValueError("inconsistent handoff")
    _unique(a.accounts)
    _unique(e.linked_id for e in a.events if e.kind == "settlement")
    _unique(e.linked_id for e in a.events if e.kind == "drp")
    if any((s.original is not None) != ("/item:" in s.locator) for s in a.sources):
        raise ValueError("invalid source locator")
    events = {e.logical_id: e for e in a.events}
    sources = {s.id: s for s in a.sources}
    ids = _unique(e.id for e in a.events)
    if len(events) != len(a.events) or ids.intersection(e.supersedes for e in a.events):
        raise ValueError("more than one active version")
    for e in a.events:
        _check_event(e, events, sources, m.revision)
        _check_time(e, events.get(e.linked_id), m, start, end)
    lots = _unique(p.id for p in (*a.lots, *a.transit))
    _unique(p.id for p in a.sales)
    for p in (*a.lots, *a.transit, *a.sales):
        origin = events.get(p.id)
        if (
            not origin
            or p.id not in p.lineage
            or not set(p.lineage) <= events.keys()
            or origin.account_id != p.account_id
            or origin.instrument_id != p.instrument_id
            or (p.basis_aud is None) != (p.basis_reason is not None)
        ):
            raise ValueError("unresolved parcel")
        if isinstance(p, Disposal):
            if (
                origin.kind != "sell"
                or p.units != -origin.quantity
                or p.gross != origin.gross
                or p.fee != origin.fee
                or p.currency != origin.currency
                or p.proceeds != p.gross - p.fee
                or (p.lot_id and (p.lot_id not in lots or p.lot_id not in p.lineage))
            ):
                raise ValueError("inconsistent disposal")
        elif p.award_id and (
            p.award_id not in p.lineage or events[p.award_id].kind != "award"
        ):
            raise ValueError("unresolved award")
    for pool in a.unresolved:
        if not set(pool.lot_ids) <= lots or any(
            i not in events or events[i].kind != "sell" for i in pool.sale_ids
        ):
            raise ValueError("unresolved selection")


def _review(a: Actuals, accounts: tuple[Account, ...], gaps: tuple[Gap, ...]) -> bytes:
    def table(headers, rows):
        head = "".join(f"<th>{escape(h)}</th>" for h in headers)
        body = "".join(
            "<tr>"
            + "".join(
                f"<td>{escape(str(x)) if x is not None else '—'}</td>" for x in row
            )
            + "</tr>"
            for row in rows
        )
        return (
            f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
            if body
            else "<p>No rows available.</p>"
        )

    controls = table(
        (
            "Currency",
            "Settled Δ",
            "Unsettled Δ",
            "Gross income",
            "Withheld",
            "Expenses",
        ),
        (
            (c.currency, c.settled, c.unsettled, c.income, c.withheld, c.expenses)
            for c in a.controls
        ),
    )
    scope = table(
        ("Account", "Admission", "History", "Quantity", "Cash", "Basis", "Awards"),
        (
            (s.id, s.ownership, s.history, s.quantity, s.cash, s.basis, s.award)
            for s in accounts
        ),
    )
    rows = table(
        (
            "Source date",
            "Group",
            "Event / version",
            "Source row",
            "Units",
            "Native gross",
            "Review",
        ),
        (
            (
                e.effective_date,
                e.group,
                f"{e.kind} v{e.version}",
                e.current_source,
                e.quantity,
                f"{e.gross:f} {e.currency}" if e.gross is not None else None,
                ", ".join(e.flags),
            )
            for e in a.events
        ),
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Accountant review · {escape(a.fy)}</title><style>
body{{font:1rem/1.4 sans-serif;max-width:72rem;margin:2rem auto;overflow-wrap:anywhere}}
table{{border-collapse:collapse;width:100%;table-layout:fixed}}td,th{{text-align:left;vertical-align:top;padding:.35rem;border:1px solid #777}}
@media print{{body{{margin:0;font-size:9pt}}tr{{break-inside:avoid}}h2{{break-after:avoid}}}}
</style></head><body><h1>Accountant review · {escape(a.fy)}</h1>
<p>Actual evidence only · owner {a.owner_ref} · revision {a.revision} · report cut {a.as_of} · known {a.known_at}.</p>
<h2>Outstanding gaps</h2><p>{escape(", ".join(gaps))}</p><p>Incomplete evidence is not zero. No estimate. See actuals.json for parcels, links and source locators.</p>
<h2>Report scope</h2>{scope}<h2>FY movement controls</h2>
<p>Posted movements, not verified balances or taxable income. Excludes context, uncertain boundaries and unmatched transfers. Do not add income to cash.</p>{controls}
<h2>Questions for the accountant</h2><ul><li>Confirm ownership, residency, investor classification and missing history.</li>
<li>Review parcel selection, any loss and reacquisition, transfer lineage and unsupported instruments.</li>
<li>Confirm dates, FX, withholding, franking, DRP, amended AMMA components, basis adjustments and ESS restrictions.</li></ul>
<h2>Evidence and context</h2>{rows}</body></html>""".encode()


_DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


@contextmanager
def _private(path: Path):
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise ValueError("absolute private path required")
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        # Darwin exposes these system aliases to tempfile. Do not follow them.
        path = Path("/private").joinpath(*path.parts[1:])
    if path.is_relative_to(Path(__file__).resolve().parents[2]):
        raise ValueError("outside checkout only")
    fd = os.open("/", _DIR)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            try:
                os.stat(".git", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError("outside checkout only")
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("private directory required")
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str) -> bytes:
    with os.fdopen(
        os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory),
        "rb",
    ) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("private regular file required")
        return stream.read()


def _file(name: str, data: bytes) -> File:
    return File(name=name, size=len(data), sha256=_digest(data))


def _verify(directory: int, owner: ID, fy: str) -> Manifest:
    m = _decode(Manifest, _read(directory, "manifest.json"))
    if (
        m.owner_ref != owner
        or m.fy != fy
        or m.content_id
        != _digest(_canonical(m.model_dump(mode="json", exclude={"content_id"})))
    ):
        raise ValueError("wrong owner, year or content ID")
    names = _unique(f.name for f in m.files)
    if not {"review.html", "actuals.json"} <= names or set(
        os.listdir(directory)
    ) != names | {"manifest.json"}:
        raise ValueError("unexpected directory contents")
    docs = {}
    for f in m.files:
        data = _read(directory, f.name)
        if f != _file(f.name, data) or (
            f.name not in ("review.html", "actuals.json") and f.name != f.sha256
        ):
            raise ValueError("file integrity failure")
        docs[f.name] = data
    a = _decode(Actuals, docs["actuals.json"])
    originals = {s.original for s in a.sources if s.copy_approved}
    if (
        originals.intersection(s.digest for s in a.sources)
        or originals != names - {"actuals.json", "review.html"}
        or any(
            s.original in originals
            and (
                not s.copy_approved or not s.available or s.account_id not in a.accounts
            )
            for s in a.sources
        )
    ):
        raise ValueError("unapproved original")
    _check(m, a)
    if docs["review.html"] != _review(a, m.ownership, m.gaps):
        raise ValueError("review does not match actuals")
    return m


def verify_bundle(path: Path, owner: ID, fy: str) -> Manifest:
    """Verify offline, without trusting file names, review markup or totals."""
    try:
        with _private(path) as directory, localcontext(prec=80):
            return _verify(directory, owner, fy)
    except (OSError, TypeError, ArithmeticError) as exc:
        raise ValueError("invalid evidence bundle") from exc


def _publish(parent: int, stage: str, name: str) -> None:
    # POSIX rename may silently replace an empty directory. Use exclusive
    # rename on both deployment targets; fail closed elsewhere.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = libc.renameatx_np, 4  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename, flag = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise OSError("exclusive rename unavailable")
    if rename(parent, os.fsencode(stage), parent, os.fsencode(name), flag) != 0:
        raise OSError(ctypes.get_errno(), "exclusive publication failed")


class PublicationError(ValueError):
    """Local storage failed while publishing a bundle."""


def export_actuals(
    db: DB, report: Report, fy: str, destination: Path, include: tuple[str, ...] = ()
) -> Manifest:
    """Publish to a new directory. Inclusion authorizes individual original digests."""
    if (
        not destination.name
        or destination.name in ("..", ".git")
        or "\0" in destination.name
    ):
        raise ValueError("invalid destination")
    try:
        with (
            _private(destination.parent) as parent,
            db.transaction(),
            localcontext(prec=80),
        ):
            if destination.name in os.listdir(parent):
                raise ValueError("destination exists")
            a, accounts, gaps = _build(db, report, fy, include)
            files = {
                "actuals.json": _encode(a),
                "review.html": _review(a, accounts, gaps),
            }
            if include:
                with _private(evidence._root()) as root:
                    for digest in include:
                        files[digest] = _read(root, digest)
            data = a.model_dump(include=set(_Header.model_fields)) | {
                "ownership": accounts,
                "residency": report.mandate.residency if report.mandate else "unknown",
                "coverage": report.valuation.reconciliation.coverage,
                "inventory_at": _closing(_year(fy)[1], a.as_of),
                "gaps": gaps,
                "files": tuple(_file(name, files[name]) for name in sorted(files)),
            }
            m = Manifest(**data, content_id="0" * 64)
            body = m.model_dump(mode="json", exclude={"content_id"})
            files["manifest.json"] = _canonical(
                body | {"content_id": _digest(_canonical(body))}
            )
            stage = ".handoff-" + uuid4().hex
            os.mkdir(stage, 0o700, dir_fd=parent)
            directory = os.open(stage, _DIR, dir_fd=parent)
            published = False
            try:
                for name, blob in files.items():
                    fd = os.open(
                        name,
                        os.O_CREAT | os.O_WRONLY | os.O_EXCL,
                        0o600,
                        dir_fd=directory,
                    )
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(blob)
                        stream.flush()
                        os.fsync(fd)
                manifest = _verify(directory, report.owner_id, fy)
                os.fsync(directory)
                _publish(parent, stage, destination.name)
                published = True
                os.fsync(parent)
                return manifest
            finally:
                try:
                    if not published:
                        for name in os.listdir(directory):
                            os.unlink(name, dir_fd=directory)
                        os.rmdir(stage, dir_fd=parent)
                finally:
                    os.close(directory)
    except OSError as exc:
        raise PublicationError("cannot publish private bundle") from exc
