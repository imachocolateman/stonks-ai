"""Approved evidence enters the journal once, under the owner's revision lock."""

import json
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import groupby
from operator import itemgetter
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from desk import evidence, transfers
from desk.db import DB, ID, Cut
from desk.imports import (
    Adjustment,
    Batch,
    Currency,
    Exchange,
    Fill,
    Income,
    Movement,
    Reinvestment,
    Row,
    Settlement,
    approve,
)
from desk.scope import Alias, next_revision, resolve, scope_at

Commodity = Currency | ID
OPENINGS = ("opening_cash", "opening_units")


class SettlementError(ValueError):
    def __init__(self, locator: str, reason: str):
        self.locator = locator
        self.reason = reason
        super().__init__(f"{locator}: {reason}")


class OpeningGap(ValueError):
    """An opening cannot be stacked with or partially replaced by history."""


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )


class Posting(_Record):
    compartment: str
    commodity: Commodity
    delta: Decimal


class Event(_Record):
    id: ID
    logical_id: ID
    account_id: ID
    batch_id: ID
    group_ref: str
    revision: int
    version: int
    zone: str
    locator: str
    instrument_id: ID | None
    data: Movement
    postings: tuple[Posting, ...]
    evidence: tuple[ID, ...]
    predecessor: ID | None = None
    reason: str | None = None
    amendment_id: ID | None = None
    execution_id: ID | None = None
    replaced_opening_id: ID | None = None

    @property
    def instant(self) -> datetime | None:
        details = self.data.details
        if isinstance(details, Fill) and details.executed_at:
            return details.executed_at.astimezone(UTC)
        return None

    @property
    def earliest(self) -> datetime:
        return self.instant or _midnight(self.data.effective_date, self.zone)

    @property
    def visible_at(self) -> datetime:
        return self.instant or _midnight(
            self.data.effective_date + timedelta(days=1), self.zone
        )

    @property
    def group(self) -> tuple[ID, str]:
        return self.batch_id, self.group_ref


class Gap(_Record):
    account_id: ID
    logical_id: ID
    reason: Literal[
        "settlement_unknown",
        "settlement_overdue",
        "cut_ambiguous",
        "history_unproven",
        "pending_adjustment",
        "selection_missing",
        "transfer_unmatched",
        "compensation_value_missing",
    ]


class Book(_Record):
    cut: Cut
    events: tuple[Event, ...]
    gaps: tuple[Gap, ...]
    pending: tuple[ID, ...]
    transfer_links: tuple[transfers.Transfer, ...] = ()
    # Only for rebuilding transferred parcels; not activity in this scope.
    origins: tuple[Event, ...] = ()
    available: None = None
    availability_reason: Literal["availability_unknown"] = "availability_unknown"

    def balance(
        self, compartment: str, commodity: Commodity, account_id: ID | None = None
    ) -> Decimal | None:
        if compartment == "transit":
            if account_id is not None:
                return None
            amounts = [
                t.transit
                for t in transfers.match(self)
                if t.commodity == commodity
                and t.source_id in self.cut.scope
                and t.target_id in self.cut.scope
            ]
            with localcontext(prec=80):
                return sum(amounts, Decimal(0)) if amounts else None
        blocked = {g.logical_id for g in self.gaps if g.reason == "transfer_unmatched"}
        deltas = [
            p.delta
            for event in self.events
            if event.logical_id not in blocked
            and (account_id is None or event.account_id == account_id)
            for p in event.postings
            if (p.compartment, p.commodity) == (compartment, commodity)
        ]
        with localcontext(prec=80):
            return sum(deltas, Decimal(0)) if deltas else None

    @property
    def digest(self) -> str:
        canonical = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        return sha256(canonical.encode()).hexdigest()


def _midnight(day: date, zone: str) -> datetime:
    return datetime.combine(day, time.min, ZoneInfo(zone)).astimezone(UTC)


def _order(event: Event) -> tuple:
    # The final key only stabilizes presentation; it is never evidence of order.
    sequence = event.data.details.sequence
    # A date-only interval ends *before* an execution exactly at next midnight.
    return (
        event.visible_at,
        event.instant is not None,
        sequence if sequence is not None else -1,
        event.logical_id,
    )


def _history(db: DB, revision: int) -> list[Event]:
    """Read stored lines, not regenerated templates. Filter versions before time."""
    params = {"revision": revision}
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            WITH latest AS (
                SELECT DISTINCT ON (logical_id) * FROM event
                WHERE revision<=%(revision)s
                ORDER BY logical_id, version DESC
            ), links AS (
                SELECT logical_id, array_agg(DISTINCT row_id ORDER BY row_id) AS evidence
                FROM evidence_link WHERE revision<=%(revision)s GROUP BY logical_id
            )
            SELECT e.id,e.logical_id,e.account_id,e.batch_id,e.group_ref,e.revision,e.version,
                   e.predecessor,e.reason,e.amendment_id,e.instrument_id,e.execution_id,e.movement,d.zone,r.locator,l.evidence,
                   b.replaced_opening_id,p.compartment,p.currency,p.instrument_id AS security,p.delta
            FROM latest e JOIN journal_batch b ON e.batch_id=b.batch_id
            JOIN source_row r ON r.id=coalesce(e.amendment_id,e.logical_id) JOIN capture c ON c.id=r.capture_id
            JOIN document d ON d.id=c.document_id JOIN links l ON l.logical_id=e.logical_id
            JOIN posting p ON p.event_id=e.id WHERE NOT e.voided ORDER BY e.id,p.line
        """,
            params,
        )
        events = []
        for _, group in groupby(rows, key=itemgetter("id")):
            records = list(group)
            lines = tuple(
                Posting(
                    compartment=r["compartment"],
                    commodity=r["currency"] or r["security"],
                    delta=r["delta"],
                )
                for r in records
            )
            row = records[0]
            for field in ("compartment", "currency", "security", "delta"):
                del row[field]
            row["data"] = Movement.model_validate_json(json.dumps(row.pop("movement")))
            row["evidence"] = tuple(row["evidence"])
            events.append(Event(**row, postings=lines))
    return sorted(events, key=_order)


def _parcel_context(
    history: list[Event], cut: Cut
) -> tuple[tuple[transfers.Transfer, ...], tuple[Event, ...]]:
    # Traverse backwards from receipts to their sources. A broker-only cut
    # still needs the plan's split/lot and restriction history, never its cash.
    links = transfers.links(history, cut)
    origins = set()
    visible = {e.logical_id for e in history if e.visible_at <= cut.as_of}
    upstream = defaultdict(set)
    for link in links:
        if isinstance(link.commodity, ID) and link.incoming_id in visible:
            upstream[link.target_id, link.commodity].add(
                (link.source_id, link.commodity)
            )
    pending = [key for key in upstream if key[0] in cut.scope]
    while pending:
        for source in upstream[pending.pop()]:
            if source[0] not in cut.scope and source not in origins:
                origins.add(source)
                pending.append(source)
    return (
        tuple(
            t
            for t in links
            if t.source_id in cut.scope
            or (t.source_id, t.commodity) in origins
            or (t.target_id in cut.scope and t.incoming_id in visible)
        ),
        tuple(
            e
            for e in history
            if (e.account_id, e.instrument_id) in origins
            and e.logical_id in visible
            and e.data.kind
            in (
                "opening_units",
                "buy",
                "sell",
                "drp",
                "dividend",
                "distribution",
                "split",
                "basis_adjustment",
                "award",
                "transfer",
            )
        ),
    )


def replay(db: DB, cut: Cut) -> Book:
    events = []
    gaps = []
    pending = []
    flagged = set()
    history = _history(db, cut.known_revision)
    links, origins = _parcel_context(history, cut)
    paired = {i for t in links for i in (t.outgoing_id, t.incoming_id)}
    for event in history:
        if event.account_id not in cut.scope:
            continue
        if event.visible_at <= cut.as_of:
            events.append(event)
            if event.data.kind == "transfer" and event.logical_id not in paired:
                gaps.append(
                    Gap(
                        account_id=event.account_id,
                        logical_id=event.logical_id,
                        reason="transfer_unmatched",
                    )
                )
            if (
                event.data.kind == "award"
                and event.data.details.action == "delivery"
                and event.data.gross is None
            ):
                gaps.append(
                    Gap(
                        account_id=event.account_id,
                        logical_id=event.logical_id,
                        reason="compensation_value_missing",
                    )
                )
            if event.data.kind in OPENINGS or (
                event.replaced_opening_id and event.replaced_opening_id not in flagged
            ):
                gaps.append(
                    Gap(
                        account_id=event.account_id,
                        logical_id=event.logical_id,
                        reason="history_unproven",
                    )
                )
                flagged.add(event.replaced_opening_id)
        elif event.earliest <= cut.as_of:
            gaps.append(
                Gap(
                    account_id=event.account_id,
                    logical_id=event.logical_id,
                    reason="cut_ambiguous",
                )
            )
    settled = {e.execution_id for e in events if e.execution_id}
    for event in events:
        if not isinstance(event.data.details, Fill) or event.logical_id in settled:
            continue
        pending.append(event.logical_id)
        due = event.data.settlement_date
        if not due or cut.as_of >= _midnight(due + timedelta(days=1), event.zone):
            gaps.append(
                Gap(
                    account_id=event.account_id,
                    logical_id=event.logical_id,
                    reason="settlement_overdue" if due else "settlement_unknown",
                )
            )
    for event in events:
        if event.data.kind == "sell" and not event.data.details.parcel_ref:
            gaps.append(
                Gap(
                    account_id=event.account_id,
                    logical_id=event.logical_id,
                    reason="selection_missing",
                )
            )
    # An approved but unpostable amendment must remain visible at the new
    # knowledge cut, without committing a revision for a failed promotion.
    rows = db.execute(
        """
        SELECT b.account_id,d.row_id,d.data->>'effective_date',b.zone
        FROM import_approval a JOIN row_decision d ON d.preview_id=a.preview_id
        JOIN source_row r ON r.id=d.row_id JOIN capture c ON c.id=r.capture_id
        JOIN document b ON b.id=c.document_id
        WHERE b.account_id=ANY(%s) AND a.revision<=%s AND d.status='candidate'
          AND d.data #>> '{details,kind}' IN ('classification','basis_adjustment')
          AND NOT EXISTS (SELECT FROM journal_batch j WHERE j.batch_id=a.id AND j.revision<=%s)
        ORDER BY d.row_id
    """,
        (list(cut.scope), cut.known_revision, cut.known_revision),
    )
    for account, row, day, zone in rows:
        if _midnight(date.fromisoformat(day), zone) <= cut.as_of:
            gaps.append(
                Gap(account_id=account, logical_id=row, reason="pending_adjustment")
            )
    return Book(
        cut=cut,
        events=tuple(events),
        pending=tuple(pending),
        gaps=tuple(gaps),
        transfer_links=links,
        origins=origins,
    )


def is_stale(db: DB, cut: Cut) -> bool:
    """Has this scope's journal or exception set changed at this instant?"""
    revision = db.execute("SELECT revision FROM owner").fetchone()[0]
    latest = cut.model_copy(update={"known_revision": revision})
    return replay(db, cut) != replay(db, latest).model_copy(update={"cut": cut})


def _instrument(db: DB, batch: Batch, row: Row, revision: int) -> Decimal | None:
    data = row.data
    on = data.effective_date
    snapshot = scope_at(db, batch.owner_id, on, revision)
    if not snapshot or not any(
        a.id == batch.account_id and a.disposition(on) == "included"
        for a in snapshot.accounts
    ):
        raise ValueError("account no longer included")
    if not data.instrument_ref:
        return None
    venue, value = data.instrument_ref.split(":", 1)
    alias = Alias(
        owner_id=batch.owner_id,
        namespace="ticker",
        venue=venue,
        value=value,
        known_revision=revision,
    )
    if resolve(db, alias, on) != row.instrument_id:
        raise ValueError("instrument identity changed")
    kind, currency, multiplier = db.execute(
        "SELECT kind,quote_currency,multiplier FROM instrument WHERE owner_id=%s AND id=%s",
        (batch.owner_id, row.instrument_id),
    ).fetchone()
    if (
        row.status == "candidate"
        and data.quantity is not None
        and (
            kind not in ("equity", "etf")
            or (data.currency and data.currency != currency)
        )
    ):
        raise ValueError("unsupported instrument or currency")
    return multiplier


def _pair(
    left: str, right: str, commodity: Commodity, delta: Decimal
) -> tuple[Posting, Posting]:
    return (
        Posting(compartment=left, commodity=commodity, delta=delta),
        Posting(compartment=right, commodity=commodity, delta=-delta),
    )


def _template(row: Row, multiplier: Decimal | None, zone: str) -> tuple[Posting, ...]:
    data = row.data
    details = data.details
    lines = []

    def pair(left: str, right: str, commodity: Commodity, delta: Decimal):
        lines.extend(_pair(left, right, commodity, delta))

    if not isinstance(details, (Exchange, Fill, Reinvestment)) and data.fee:
        raise ValueError("unexpected extra fee")
    if not isinstance(details, Fill) and data.settlement_date not in (
        None,
        data.effective_date,
    ):
        raise ValueError("unsupported separate settlement date")
    match data.kind:
        case "transfer":
            if data.quantity is not None:
                if data.quantity < 0 and not details.parcel_ref:
                    raise ValueError("outgoing units require parcel evidence")
                pair("units", "transit", row.instrument_id, data.quantity)
            else:
                if row.instrument_id or details.parcel_ref:
                    raise ValueError("cash transfer cannot reference a security")
                pair("settled", "transit", data.currency, data.gross)
        case "award":
            if details.action == "delivery":
                pair("units", "compensation", row.instrument_id, data.quantity)
                if data.gross is not None:
                    if data.gross <= 0:
                        raise ValueError("expected positive delivery value")
                    pair("compensation_value", "memo", data.currency, data.gross)
            else:
                if data.gross is not None:
                    raise ValueError("unexpected award cash; use independent evidence")
                pair("award_memo", "award_control", row.instrument_id, data.quantity)
        case "opening_units":
            if data.gross is not None or (
                details.acquired and details.acquired > data.effective_date
            ):
                raise ValueError("invalid opening units")
            pair("units", "opening_equity", row.instrument_id, data.quantity)
        case "opening_cash":
            pair("settled", "opening_equity", data.currency, data.gross)
        case "deposit" | "withdrawal":
            pair("settled", "external_capital", data.currency, data.gross)
        case "fee":
            pair("settled", "expense", data.currency, data.gross)
        case "buy" | "sell":
            if (
                details.executed_at
                and details.executed_at.astimezone(ZoneInfo(zone)).date()
                != data.effective_date
            ):
                raise ValueError("execution outside local trade date")
            if -data.quantity * details.price * multiplier != data.gross:
                raise ValueError("fill gross mismatch")
            pair("units", "market", row.instrument_id, data.quantity)
            pair("unsettled", "market", data.currency, data.gross)
            if data.fee:
                pair("unsettled", "expense", data.currency, -data.fee)
        case "split":
            if data.quantity is not None:
                raise ValueError("split needs a ratio, not an additional unit movement")
            # Complete after ordering, when the pre-split balance is known.
        case "dividend" | "distribution" | "interest":
            if (data.kind == "interest" and not details.payment) or (
                details.payment and details.payment != data.effective_date
            ):
                raise ValueError(
                    "cash income requires matching payment date; accruals unsupported"
                )
            if details.entitlement and details.entitlement > data.effective_date:
                raise ValueError("entitlement after payment")
            # Direct DRP uses clearing instead of cash; complete after linking.
        case "drp":
            if details.direct is None:
                raise ValueError("DRP requires direct or cash evidence")
            source = "drp_clearing" if details.direct else "settled"
            pair("units", "market", row.instrument_id, data.quantity)
            pair(source, "market", data.currency, data.gross)
            if data.fee:
                pair(source, "expense", data.currency, -data.fee)
        case "basis_adjustment" | "classification":
            if data.quantity is not None or not details.period.end:
                raise ValueError("expected a noncash adjustment with finite coverage")
            pair(data.kind, "memo", data.currency, data.gross)
        case "settlement":
            pair("settled", "unsettled", data.currency, data.gross)
        case "fx":
            principal = -data.gross - (data.fee if details.fee_included else 0)
            if principal != details.received * details.rate:
                raise ValueError("FX rate does not explain principal")
            pair("settled", "fx_clearing", data.currency, -principal)
            pair("settled", "fx_clearing", details.received_currency, details.received)
            if data.fee:
                pair("settled", "expense", data.currency, -data.fee)
        case _:
            raise ValueError("unsupported journal template")
    return tuple(lines)


def _settlements(events: list[Event]) -> dict[ID, ID]:
    fills = defaultdict(list)
    for event in events:
        if isinstance(event.data.details, Fill) and event.data.external_id:
            fills[event.account_id, event.data.external_id].append(event)
    linked = {}
    used = set()
    # Inspect existing links first so a duplicate cites the new settlement.
    for event in sorted(events, key=lambda e: e.revision):
        data = event.data
        if not isinstance(data.details, Settlement):
            continue
        matches = fills[event.account_id, data.details.execution_ref]
        if len(matches) != 1:
            raise SettlementError(
                event.locator, "ambiguous" if matches else "unmatched"
            )
        fill = matches[0]
        if fill.logical_id in used:
            raise SettlementError(event.locator, "duplicate")
        trade = fill.data
        if (
            event.execution_id not in (None, fill.logical_id)
            or event.instrument_id not in (None, fill.instrument_id)
            or data.currency != trade.currency
            or data.gross != trade.gross - trade.fee
            or data.effective_date < trade.effective_date
            or trade.settlement_date not in (None, data.effective_date)
            or event.visible_at < fill.visible_at
        ):
            raise SettlementError(event.locator, "inconsistent settlement")
        linked[event.logical_id] = fill.logical_id
        used.add(fill.logical_id)
    return linked


def resolve_event(events: list[Event], source: Event, ref: str) -> Event:
    matches = [
        event
        for event in events
        if event.account_id == source.account_id
        and event.instrument_id == source.instrument_id
        and ref in (event.data.external_id, str(event.logical_id))
    ]
    if len(matches) != 1:
        raise ValueError("missing or ambiguous scoped event reference")
    return matches[0]


def reinvestments(events: list[Event]) -> dict[ID, Event]:
    distributions = [e for e in events if e.data.kind in ("dividend", "distribution")]
    linked = {}
    for event in events:
        data = event.data
        if data.kind != "drp":
            continue
        income = resolve_event(distributions, event, data.details.distribution_ref)
        if (
            income.logical_id in linked
            or income.visible_at > event.visible_at
            or income.data.currency != data.currency
            or -data.gross + data.fee > income.data.gross - income.data.details.withheld
        ):
            raise ValueError("duplicate or inconsistent DRP")
        linked[income.logical_id] = event
    return linked


def _income_lines(event: Event, drp: Event | None) -> tuple[Posting, ...]:
    data = event.data
    direct = drp and drp.data.details.direct
    target = "drp_clearing" if direct else "settled"
    lines = _pair(target, "income", data.currency, data.gross)
    lines += _pair(target, "withholding", data.currency, -data.details.withheld)
    if direct:
        residual = data.gross - data.details.withheld + drp.data.gross - drp.data.fee
        if residual:
            lines += _pair("settled", target, data.currency, residual)
    return lines


def _supersede(history: list[Event], additions: list[Event]) -> None:
    replaced = set()
    groups = {}
    for i, event in enumerate(additions):
        details = event.data.details
        if not isinstance(details, Adjustment) or not details.supersedes:
            continue
        old = resolve_event(
            [e for e in history if e.data.kind == details.kind],
            event,
            details.supersedes,
        )
        if (
            old.id in replaced
            or old.group != groups.setdefault(event.group, old.group)
            or old.data.details.period != details.period
            or old.data.details.allocation_ref != details.allocation_ref
            or old.data.currency != event.data.currency
        ):
            raise ValueError("inconsistent replacement group or scope")
        replaced.add(old.id)
        additions[i] = event.model_copy(
            update={
                "logical_id": old.logical_id,
                "version": old.version + 1,
                "predecessor": old.id,
                "reason": details.authority,
                "amendment_id": event.logical_id,
                "evidence": (*old.evidence, event.logical_id),
            }
        )
    if not replaced:
        return
    prior_groups = set(groups.values())
    if len(prior_groups) != len(groups):
        raise ValueError("fragmented replacement group")
    if any(e.group in prior_groups and e.id not in replaced for e in history):
        raise ValueError("incomplete replacement group")
    if any(
        e.group in groups and not isinstance(e.data.details, Adjustment)
        for e in additions
    ):
        raise ValueError("noncash replacement group required")
    history[:] = [event for event in history if event.id not in replaced]


def _complete(history: list[Event], additions: list[Event]) -> list[Event]:
    from desk.lots import proportional

    events = history + additions
    linked = reinvestments(events)
    paired = {leg.id for pair in transfers.pairs(events) for leg in pair}
    positions = defaultdict(Decimal)
    complete = {}
    for event in sorted(events, key=_order):
        data = event.data
        key = event.account_id, event.instrument_id
        if isinstance(data.details, Income):
            lines = _income_lines(event, linked.get(event.logical_id))
        elif data.kind == "split":
            before = positions[key]
            after = proportional(
                before, data.details.numerator, data.details.denominator
            )
            if before <= 0 or after <= 0 or before == after:
                raise ValueError("invalid split balance")
            lines = _pair(
                "units", "transformation", event.instrument_id, after - before
            )
            positions[key] = after
        else:
            if data.kind != "transfer" or event.id in paired:
                for line in event.postings:
                    if line.compartment == "units":
                        positions[key] += line.delta
            continue
        if event.postings and event.postings != lines:
            raise ValueError(f"{data.kind} requires linked correction")
        complete[event.id] = event.model_copy(update={"postings": lines})
    return [complete.get(e.id, e) for e in additions]


def _seed(event: Event) -> tuple[str, Commodity, Decimal]:
    if event.data.kind == "opening_units":
        return "units", event.instrument_id, event.data.quantity
    if event.data.kind == "opening_cash":
        return "settled", event.data.currency, event.data.gross
    raise OpeningGap("target is not an opening")


def _check_openings(events: list[Event]) -> None:
    indexed = {}
    for event in events:
        if event.data.kind in OPENINGS:
            compartment, commodity, _ = _seed(event)
            key = event.account_id, compartment, commodity
            if key in indexed:
                raise OpeningGap("duplicate opening")
            indexed[key] = event
    for event in events:
        for line in event.postings:
            opening = indexed.get((event.account_id, line.compartment, line.commodity))
            if not opening or event == opening or event.earliest >= opening.visible_at:
                continue
            if (
                event.data.effective_date == opening.data.effective_date
                and event.zone == opening.zone
            ):
                # An explicit starting cash balance and its own day's statement
                # movements are one end-of-day observation, not intraday liquidity.
                if line.compartment == "settled" and event.batch_id == opening.batch_id:
                    continue
                start, sequence = (
                    opening.data.details.sequence,
                    event.data.details.sequence,
                )
                if (
                    start is not None
                    and sequence is not None
                    and start < sequence
                    and event.visible_at >= opening.visible_at
                ):
                    continue
            raise OpeningGap("opening overlaps activity; reviewed bridge required")


def _validate_history(events: list[Event]) -> dict[ID, ID]:
    from desk.lots import validate_lots

    ordered = sorted(events, key=_order)
    _check_openings(ordered)
    if ordered:
        cut = Cut(
            as_of=ordered[-1].visible_at,
            known_revision=max(e.revision for e in ordered),
            scope=tuple(dict.fromkeys(e.account_id for e in ordered)),
        )
        validate_lots(
            Book(
                cut=cut,
                events=tuple(ordered),
                pending=(),
                gaps=(),
                transfer_links=transfers.links(ordered, cut),
            )
        )
    return _settlements(ordered)


def _bridge(history: list[Event], additions: list[Event], opening_id: ID) -> Event:
    opening = next((e for e in history if e.id == opening_id), None)
    if (
        not opening
        or opening.replaced_opening_id
        or any(e.group == opening.group and e.id != opening_id for e in history)
    ):
        raise OpeningGap("a current standalone opening is required")
    compartment, commodity, amount = _seed(opening)
    total = Decimal(0)
    for event in additions:
        lines = [
            p.delta
            for p in event.postings
            if (p.compartment, p.commodity) == (compartment, commodity)
        ]
        if (
            not lines
            or event.account_id != opening.account_id
            or event.visible_at > opening.earliest
        ):
            raise OpeningGap("history must bridge the same opening dimension and cut")
        total += sum(lines)
    if not any(e.data.kind not in OPENINGS for e in additions) or amount != total:
        raise OpeningGap("incomplete opening bridge")
    return opening


def _tombstone(db: DB, ids: list[ID], reason: str, revision: int) -> None:
    db.execute(
        """INSERT INTO event (owner_id,account_id,batch_id,group_ref,logical_id,
        revision,version,predecessor,reason,voided,instrument_id,movement,execution_id,line_count)
        SELECT owner_id,account_id,batch_id,group_ref,logical_id,%s,version+1,id,%s,true,
            instrument_id,movement,execution_id,0 FROM event WHERE id=ANY(%s)""",
        (revision, reason, ids),
    )


def _insert(db: DB, owner_id: ID, event: Event, execution_id: ID | None) -> None:
    db.execute(
        """INSERT INTO event (id,owner_id,account_id,batch_id,group_ref,logical_id,revision,
        instrument_id,movement,execution_id,line_count,version,predecessor,reason,amendment_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            event.id,
            owner_id,
            event.account_id,
            event.batch_id,
            event.group_ref,
            event.logical_id,
            event.revision,
            event.instrument_id,
            Jsonb(event.data.model_dump(mode="json")),
            execution_id,
            len(event.postings),
            event.version,
            event.predecessor,
            event.reason,
            event.amendment_id,
        ),
    )
    with db.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO posting (owner_id,event_id,account_id,line,compartment,currency,instrument_id,delta)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            [
                (
                    owner_id,
                    event.id,
                    event.account_id,
                    i,
                    p.compartment,
                    p.commodity if isinstance(p.commodity, str) else None,
                    p.commodity if isinstance(p.commodity, ID) else None,
                    p.delta,
                )
                for i, p in enumerate(event.postings, 1)
            ],
        )


def _promote(
    db: DB,
    batch: Batch,
    expected_revision: int,
    opening_id: ID | None,
    reason: str | None,
) -> int:
    with db.transaction(), localcontext(prec=80):
        approved = db.execute(
            """SELECT p.id,p.revision,d.zone FROM import_approval a
            JOIN owner o ON o.id=a.owner_id JOIN import_preview p ON p.id=a.preview_id
            JOIN capture c ON c.id=p.capture_id JOIN document d ON d.id=c.document_id
            WHERE a.id=%s AND o.id=%s FOR UPDATE OF o""",
            (batch.id, batch.owner_id),
        ).fetchone()
        if not approved:
            raise ValueError("unknown approval")
        stored = approve(db, approved[0], approved[1])
        if stored.model_dump(mode="json") != batch.model_dump(mode="json"):
            raise ValueError("batch differs from stored approval")
        batch = stored
        prior = db.execute(
            "SELECT revision,replaced_opening_id,reason FROM journal_batch WHERE batch_id=%s",
            (batch.id,),
        ).fetchone()
        if prior:
            if prior[1:] != (opening_id, reason):
                raise ValueError("batch already used for another operation")
            return prior[0]
        with next_revision(db, batch.owner_id, expected_revision) as revision:
            evidence.verify(db, batch.digest)
            if batch.original_digest:
                evidence.verify(db, batch.original_digest)
            for row in batch.controls + batch.corroborations:
                _instrument(db, batch, row, expected_revision)
            additions = []
            for group in batch.groups:
                for row in group.rows:
                    multiplier = _instrument(db, batch, row, expected_revision)
                    additions.append(
                        Event(
                            id=uuid4(),
                            logical_id=row.id,
                            account_id=batch.account_id,
                            batch_id=batch.id,
                            group_ref=group.group_ref,
                            revision=revision,
                            version=1,
                            zone=approved[2],
                            locator=row.locator,
                            instrument_id=row.instrument_id,
                            data=row.data,
                            postings=_template(row, multiplier, approved[2]),
                            evidence=(row.id,),
                            replaced_opening_id=opening_id,
                        )
                    )
            history = _history(db, expected_revision)
            _supersede(history, additions)
            additions = _complete([e for e in history if e.id != opening_id], additions)
            if opening_id is not None:
                if batch.quarantines:
                    raise OpeningGap("cannot bridge with quarantined history")
                if any(e.data.kind == "transfer" for e in additions):
                    raise OpeningGap("transfer cannot independently prove opening")
                opening = _bridge(history, additions, opening_id)
                history.remove(opening)
            linked = _validate_history(history + additions)
            if opening_id is not None:
                _tombstone(db, [opening_id], reason, revision)
            db.execute(
                """INSERT INTO journal_batch (batch_id,owner_id,revision,replaced_opening_id,reason)
                VALUES (%s,%s,%s,%s,%s)""",
                (batch.id, batch.owner_id, revision, opening_id, reason),
            )
            for event in additions:
                _insert(db, batch.owner_id, event, linked.get(event.logical_id))
            checkpoint = db.execute(
                """INSERT INTO job(work_key,status,checkpoint,completed_at)
                VALUES (%s,'succeeded',%s,clock_timestamp()) ON CONFLICT (work_key) DO NOTHING""",
                (f"journal:{batch.id}", Jsonb({"revision": revision})),
            )
            if not checkpoint.rowcount:
                raise ValueError("journal work key in use")
            return revision


def post(db: DB, batch: Batch, expected_revision: int) -> int:
    """Promote one stored approval or return its original posting revision."""
    return _promote(db, batch, expected_revision, None, None)


def replace_opening(
    db: DB, batch: Batch, opening_id: ID, reason: str, expected_revision: int
) -> int:
    """Exchange one starting balance for reviewed history through its local start."""
    if not isinstance(opening_id, ID) or not reason.strip():
        raise OpeningGap("opening and review reason required")
    return _promote(db, batch, expected_revision, opening_id, reason)


def void(db: DB, event_id: ID, reason: str, expected_revision: int) -> int:
    """Retire all connected groups, including settlements in later batches."""
    if not reason.strip():
        raise ValueError("void reason required")
    with db.transaction(), localcontext(prec=80):
        target = db.execute(
            "SELECT owner_id FROM event WHERE id=%s", (event_id,)
        ).fetchone()
        if not target:
            raise ValueError("unknown event")
        (owner_id,) = target
        with next_revision(db, owner_id, expected_revision) as revision:
            history = _history(db, expected_revision)
            current = next((e for e in history if e.id == event_id), None)
            if not current:
                raise ValueError("event no longer current")
            groups = {e.logical_id: e.group for e in history}
            adjacent = defaultdict(set)
            for out, inc in transfers.pairs(history):
                adjacent[out.group].add(inc.group)
                adjacent[inc.group].add(out.group)
            for income, drp in reinvestments(history).items():
                adjacent[groups[income]].add(drp.group)
                adjacent[drp.group].add(groups[income])
            for event in history:
                if event.execution_id:
                    other = groups[event.execution_id]
                    adjacent[other].add(event.group)
                    adjacent[event.group].add(other)
            removed = set()
            pending = [current.group]
            while pending:
                group = pending.pop()
                removed.add(group)
                pending.extend(adjacent[group] - removed)
            _validate_history([e for e in history if e.group not in removed])
            retiring = [e for e in history if e.group in removed]
            if any(e.replaced_opening_id for e in retiring):
                # No partial bridge reversal, nor a whole reversal without a
                # new version restoring the original opening and its evidence.
                raise OpeningGap("void would dismantle an opening bridge")
            _tombstone(db, [e.id for e in retiring], reason, revision)
            return revision
