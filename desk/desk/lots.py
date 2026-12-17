"""Replay parcel, income and attribution evidence at the journal's two cuts."""

from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from graphlib import TopologicalSorter

from pydantic import BaseModel, ConfigDict

from desk.awards import AwardState, Restriction, tranche_states
from desk.db import ID
from desk.imports import Currency, Income
from desk.journal import Book, Event, reinvestments, resolve_event


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )


class Lot(_Record):
    id: ID
    account_id: ID
    instrument_id: ID
    acquired: date | None
    original_units: Decimal
    units: Decimal | None
    currency: Currency | None
    consideration: Decimal | None
    fee: Decimal | None
    native_cost: Decimal | None
    basis_aud: Decimal | None
    basis_reason: str | None
    lineage: tuple[ID, ...]
    award_id: ID | None = None
    restriction: Restriction | None = None
    clearance: bool | None = None


class Sale(_Record):
    id: ID
    account_id: ID
    instrument_id: ID
    lot_id: ID | None
    units: Decimal
    currency: Currency
    gross: Decimal
    fee: Decimal
    proceeds: Decimal
    native_cost: Decimal | None
    basis_aud: Decimal | None
    basis_reason: str | None
    lineage: tuple[ID, ...]


class UnresolvedPool(_Record):
    account_id: ID
    instrument_id: ID
    units: Decimal
    lot_ids: tuple[ID, ...]
    sale_ids: tuple[ID, ...]


class Payment(_Record):
    id: ID
    account_id: ID
    instrument_id: ID | None
    kind: str
    currency: Currency
    gross: Decimal
    withheld: Decimal
    franking: Decimal | None
    drp_id: ID | None
    reinvested: Decimal
    net_cash: Decimal
    classifications: tuple[Event, ...]


class Inventory(_Record):
    lots: tuple[Lot, ...]
    sales: tuple[Sale, ...]
    unresolved: tuple[UnresolvedPool, ...]
    income: tuple[Payment, ...]
    transit: tuple[Lot, ...] = ()


def proportional(total: Decimal, part: Decimal, whole: Decimal) -> Decimal:
    value = total * part / whole
    if value.as_tuple().exponent < -18:
        value = value.quantize(Decimal("1e-18"), rounding=ROUND_HALF_EVEN)
    return value


def _payment(event: Event, drp: Event | None, classifications: list[Event]) -> Payment:
    data = event.data
    return Payment(
        id=event.logical_id,
        account_id=event.account_id,
        instrument_id=event.instrument_id,
        kind=data.kind,
        currency=data.currency,
        gross=data.gross,
        withheld=data.details.withheld,
        franking=data.details.franking,
        drp_id=drp.logical_id if drp else None,
        reinvested=-drp.data.gross if drp else Decimal(0),
        net_cash=sum(
            (
                p.delta
                for e in (event, drp)
                if e
                for p in e.postings
                if p.compartment == "settled"
            ),
            Decimal(0),
        ),
        classifications=tuple(classifications),
    )


def _income(events: list[Event]) -> tuple[Payment, ...]:
    payments = [e for e in events if isinstance(e.data.details, Income)]
    linked = reinvestments(events)
    components = defaultdict(list)
    for event in events:
        data = event.data
        if data.kind != "classification":
            continue
        details = data.details
        income = resolve_event(payments, event, details.allocation_ref)
        if (
            not details.component
            or data.currency != income.data.currency
            or income.visible_at > event.visible_at
            or income.data.effective_date not in details.period.dates()
            or any(
                e.data.details.component == details.component
                for e in components[income.logical_id]
            )
        ):
            raise ValueError("duplicate or inconsistent income classification")
        components[income.logical_id].append(event)
    return tuple(
        _payment(e, linked.get(e.logical_id), components[e.logical_id])
        for e in payments
    )


def _acquire(event: Event, parent: ID | None, award: AwardState | None) -> Lot:
    data = event.data
    if award:
        acquired = data.effective_date
        consideration = cost = data.gross
        basis = None
        missing = "ess_basis_unknown"
    elif data.kind == "opening_units":
        acquired = data.details.acquired
        consideration = cost = None
        basis = data.details.basis_aud
        missing = "opening_basis_unknown"
    else:
        acquired = data.effective_date
        consideration = -data.gross
        cost = consideration + data.fee
        basis = cost if data.currency == "AUD" else None
        missing = "aud_basis_unknown"
    return Lot(
        id=event.logical_id,
        account_id=event.account_id,
        instrument_id=event.instrument_id,
        acquired=acquired,
        original_units=data.quantity,
        units=data.quantity,
        currency=data.currency,
        consideration=consideration,
        fee=data.fee,
        native_cost=cost,
        basis_aud=basis,
        basis_reason=missing if basis is None else None,
        lineage=(parent, event.logical_id) if parent else (event.logical_id,),
        award_id=event.logical_id if award else None,
        restriction=award.restriction if award else None,
        clearance=award.clearance if award else None,
    )


def _take(
    total: Decimal | None, units: Decimal, remaining: Decimal
) -> tuple[Decimal | None, Decimal | None]:
    if total is None:
        return None, None
    # The last allocation consumes exactly what earlier rounded slices left.
    used = total if units == remaining else proportional(total, units, remaining)
    return used, total - used


def _move(event: Event, lot: Lot) -> tuple[Lot, Lot]:
    units = -event.data.quantity
    if lot.units is None or units > lot.units:
        raise ValueError("negative or unresolved transfer allocation")
    cost, left = _take(lot.native_cost, units, lot.units)
    basis, aud = _take(lot.basis_aud, units, lot.units)
    lineage = (*lot.lineage, event.logical_id)
    retained = lot.model_copy(
        update={
            "units": lot.units - units,
            "native_cost": left,
            "basis_aud": aud,
            "lineage": lineage,
        }
    )
    moving = lot.model_copy(
        update={
            "id": event.logical_id,
            "original_units": units,
            # The originating lot keeps its purchase facts. This is a cost
            # allocation linked to that lot, not a second consideration/fee.
            "consideration": None,
            "fee": None,
            "units": units,
            "native_cost": cost,
            "basis_aud": basis,
            "lineage": lineage,
        }
    )
    return retained, moving


def _dispose(event: Event, lot: Lot | None) -> tuple[Sale, Lot | None]:
    data = event.data
    units = -data.quantity
    cost = basis = None
    reason = "selection_missing"
    lineage = (event.logical_id,)
    if lot:
        if lot.units is None or units > lot.units:
            raise ValueError("negative or unresolved parcel allocation")
        cost, left = _take(lot.native_cost, units, lot.units)
        basis, aud = _take(lot.basis_aud, units, lot.units)
        reason = lot.basis_reason
        lineage = (*lot.lineage, event.logical_id)
        lot = lot.model_copy(
            update={
                "units": lot.units - units,
                "native_cost": left,
                "basis_aud": aud,
                "lineage": lineage,
            }
        )
    sale = Sale(
        id=event.logical_id,
        account_id=event.account_id,
        instrument_id=event.instrument_id,
        lot_id=lot.id if lot else None,
        units=units,
        currency=data.currency,
        gross=data.gross,
        fee=data.fee,
        proceeds=data.gross - data.fee,
        native_cost=cost,
        basis_aud=basis,
        basis_reason=reason,
        lineage=lineage,
    )
    return sale, lot


def _adjust(event: Event, lot: Lot) -> Lot:
    data = event.data
    if (
        data.currency != "AUD"
        or data.effective_date not in data.details.period.dates()
        or not lot.units
        or lot.basis_aud is None
    ):
        raise ValueError(
            "adjustment needs an open parcel with reviewed AUD basis and coverage"
        )
    basis = lot.basis_aud + data.gross
    if basis < 0:
        raise ValueError("negative basis requires accountant review")
    return lot.model_copy(
        update={"basis_aud": basis, "lineage": (*lot.lineage, event.logical_id)}
    )


def _require_sequence(previous: Event, event: Event) -> None:
    a, b = previous.data, event.data
    if (
        previous.zone != event.zone
        or a.effective_date != b.effective_date
        or a.details.sequence is None
        or b.details.sequence is None
        or a.details.sequence >= b.details.sequence
    ):
        raise ValueError("ambiguous unit or basis order")


def _acquisition(event: Event) -> bool:
    data = event.data
    return (
        data.kind in ("opening_units", "buy", "drp")
        or (data.kind == "award" and data.details.action == "delivery")
        or (data.kind == "transfer" and data.quantity is not None and data.quantity > 0)
    )


def _split(
    event: Event, lots: dict[ID, Lot], pool: UnresolvedPool | None, origins: list[Event]
) -> UnresolvedPool | None:
    active = [lot for lot in lots.values() if lot.units]
    before = sum((lot.units for lot in active), pool.units if pool else Decimal(0))
    details = event.data.details
    after = proportional(before, details.numerator, details.denominator)
    if (
        before <= 0
        or after <= 0
        or after - before
        != next(p.delta for p in event.postings if p.compartment == "units")
    ):
        raise ValueError("split inconsistent with unit history")
    remaining = after
    for i, lot in enumerate(active):
        units = proportional(lot.units, details.numerator, details.denominator)
        if not (pool and pool.units) and i == len(active) - 1 and remaining != units:
            # Choosing the final rounding slice affects future allocations.
            last = next(origin for origin in origins if origin.logical_id == lot.id)
            for prior in origins:
                if (
                    prior.logical_id != lot.id
                    and prior.logical_id in lots
                    and lots[prior.logical_id].units
                    and _overlaps(prior, last)
                ):
                    _require_sequence(prior, last)
            units = remaining
        if units <= 0:
            raise ValueError("split requires fractional entitlement evidence")
        remaining -= units
        lots[lot.id] = lot.model_copy(
            update={"units": units, "lineage": (*lot.lineage, event.logical_id)}
        )
    if pool and pool.units:
        if remaining <= 0:
            raise ValueError("invalid split remainder")
        return pool.model_copy(update={"units": remaining})
    return pool


def _overlaps(prior: Event, event: Event) -> bool:
    return prior.visible_at > event.earliest or (
        prior.visible_at == event.earliest and prior.instant is not None
    )


def _parcels(
    book: Book, parents: dict[ID, ID], income: tuple[Payment, ...]
) -> Inventory:
    events = book.events + book.origins
    awards = {i: state for state in tranche_states(events) for i in state.delivery_ids}
    receipts = {t.incoming_id: t.outgoing_id for t in book.transfer_links}
    paired = set(receipts) | set(receipts.values())
    # Preserve each account's evidenced order. Same-day reciprocal movements
    # add a dependency across accounts, never a UUID-based acquisition order.
    positions = defaultdict(list)
    order = TopologicalSorter()
    rows = {}
    for event in events:
        data = event.data
        if data.kind == "transfer" and (
            data.quantity is None or event.logical_id not in paired
        ):
            continue
        if not _acquisition(event) and data.kind not in (
            "transfer",
            "sell",
            "split",
            "basis_adjustment",
        ):
            continue
        key = event.account_id, event.instrument_id
        i = event.logical_id
        order.add(i)
        if positions[key]:
            order.add(i, positions[key][-1].logical_id)
        if i in receipts:
            order.add(i, receipts[i])
        rows[i] = (key, len(positions[key]), event)
        positions[key].append(event)
    sources = {
        k: [e for e in group if _acquisition(e)] for k, group in positions.items()
    }
    held = defaultdict(dict)
    pools = {}
    moving = {}
    sales = []
    claims = defaultdict(list)
    for logical_id in order.static_order():
        key, index, event = rows[logical_id]
        events, origins, lots, pool = (
            positions[key],
            sources[key],
            held[key],
            pools.get(key),
        )
        # Earliest possible time need not increase with visibility (intraday
        # fills can be followed by a whole-day fact). Scan back to a safe cut.
        for i in range(index - 1, -1, -1):
            prior = events[i]
            if not _overlaps(prior, event):
                break
            # Commuting changes do not require an invented source sequence.
            a, b = prior.data, event.data
            if _acquisition(prior) and _acquisition(event):
                continue
            if a.kind == b.kind == "basis_adjustment" and (a.gross >= 0) == (
                b.gross >= 0
            ):
                continue
            _require_sequence(prior, event)
        data = event.data
        if event.logical_id in receipts:
            moved = moving.pop(receipts[event.logical_id])
            lots[event.logical_id] = moved.model_copy(
                update={
                    "id": event.logical_id,
                    "account_id": event.account_id,
                    "lineage": (*moved.lineage, event.logical_id),
                }
            )
        elif _acquisition(event):
            lots[event.logical_id] = _acquire(
                event, parents.get(event.logical_id), awards.get(event.logical_id)
            )
        elif data.kind == "split":
            pool = _split(event, lots, pool, origins)
        elif data.kind == "sell" and not data.details.parcel_ref:
            affected = [lot for lot in lots.values() if lot.units]
            balance = (
                sum((lot.units for lot in affected), pool.units if pool else Decimal(0))
                + data.quantity
            )
            if balance < 0:
                raise ValueError("negative unit history")
            pool = UnresolvedPool(
                account_id=event.account_id,
                instrument_id=event.instrument_id,
                units=balance,
                lot_ids=(pool.lot_ids if pool else ())
                + tuple(lot.id for lot in affected),
                sale_ids=(pool.sale_ids if pool else ()) + (event.logical_id,),
            )
            for lot in affected:
                lots[lot.id] = lot.model_copy(
                    update={
                        "units": None,
                        "basis_aud": None,
                        "native_cost": None,
                        "basis_reason": "selection_missing",
                    }
                )
            sale, _ = _dispose(event, None)
            sales.append(sale)
        else:
            ref = (
                data.details.parcel_ref
                if data.kind in ("sell", "transfer")
                else data.details.allocation_ref
            )
            origin = resolve_event(origins, event, ref)
            if origin.logical_id not in lots:
                raise ValueError("allocation before acquisition")
            lot = lots[origin.logical_id]
            if data.kind == "transfer":
                lots[lot.id], moving[event.logical_id] = _move(event, lot)
            elif data.kind == "sell":
                sale, lots[lot.id] = _dispose(event, lot)
                sales.append(sale)
            else:
                coverage = claims[lot.id, data.details.component]
                period = data.details.period
                if any(
                    prior.start < period.end and period.start < prior.end
                    for prior in coverage
                ):
                    raise ValueError("overlapping adjustment requires supersession")
                coverage.append(period)
                lots[lot.id] = _adjust(event, lot)
        if pool:
            pools[key] = pool
    scope = book.cut.scope
    transit = {t.outgoing_id for t in book.transfer_links if t.transit}
    return Inventory(
        lots=tuple(
            lot
            for (account, _), lots in held.items()
            if account in scope
            for lot in lots.values()
        ),
        sales=tuple(s for s in sales if s.account_id in scope),
        unresolved=tuple(p for p in pools.values() if p.account_id in scope),
        income=income,
        transit=tuple(lot for i, lot in moving.items() if i in transit),
    )


def inventory(book: Book) -> Inventory:
    with localcontext(prec=80, rounding=ROUND_HALF_EVEN):
        income = _income(list(book.events))
        parents = {p.drp_id: p.id for p in income if p.drp_id}
        parents.update(
            {
                drp.logical_id: origin
                for origin, drp in reinvestments(list(book.origins)).items()
            }
        )
        return _parcels(book, parents, income)


def validate_lots(book: Book) -> None:
    inventory(book)
