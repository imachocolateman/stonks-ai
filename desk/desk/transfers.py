"""Pair evidenced reciprocal movements, never inferred sales or deposits."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from desk.db import ID, Cut
from desk.imports import Currency

if TYPE_CHECKING:
    from desk.journal import Book, Event


class Transfer(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    reference: str
    component: str | None
    source_id: ID
    target_id: ID
    outgoing_id: ID
    incoming_id: ID
    sent: date
    received: date
    commodity: Currency | ID
    amount: Decimal
    flow: Decimal
    transit: Decimal


def pairs(events: list["Event"]) -> list[tuple["Event", "Event"]]:
    """Match at the knowledge revision, before applying the reporting instant.

    A component identifies one explicit slice, not permission to divide an
    aggregate by guessing. A third leg would invalidate an existing pairing.
    """
    groups = defaultdict(list)
    for event in events:
        data = event.data
        if data.kind != "transfer":
            continue
        d = data.details
        endpoints = frozenset((str(event.account_id), d.counterparty_ref))
        groups[endpoints, d.reference, d.component].append(event)

    result = []
    for (endpoints, _, _), legs in groups.items():
        if len(legs) > 2:
            raise ValueError("ambiguous transfer; split components explicitly")
        if len(endpoints) != 2 or len(legs) != 2:
            continue
        out, inc = sorted(legs, key=lambda e: e.data.quantity or e.data.gross)
        a, b = out.data, inc.data
        if (
            out.account_id == inc.account_id
            or out.instrument_id != inc.instrument_id
            or a.currency != b.currency
            or (a.quantity or a.gross) != (b.quantity or b.gross).copy_negate()
            or (b.details.parcel_ref and b.details.parcel_ref != a.details.parcel_ref)
            or (
                not (out.zone == inc.zone and a.effective_date == b.effective_date)
                and (
                    a.effective_date >= b.effective_date
                    or out.visible_at > inc.earliest
                )
            )
        ):
            continue
        result.append((out, inc))
    return result


def links(events: list["Event"], cut: Cut) -> tuple[Transfer, ...]:
    result = []
    for out, inc in pairs(events):
        if out.visible_at > cut.as_of:
            continue
        a, b = out.data, inc.data
        amount = b.quantity or b.gross
        internal = out.account_id in cut.scope and inc.account_id in cut.scope
        received = inc.visible_at <= cut.as_of
        flow = Decimal(0)
        if not internal:
            if out.account_id in cut.scope:
                flow = amount.copy_negate()
            elif received and inc.account_id in cut.scope:
                flow = amount
        result.append(
            Transfer(
                reference=a.details.reference,
                component=a.details.component,
                source_id=out.account_id,
                target_id=inc.account_id,
                outgoing_id=out.logical_id,
                incoming_id=inc.logical_id,
                sent=a.effective_date,
                received=b.effective_date,
                commodity=out.instrument_id or a.currency,
                amount=amount,
                flow=flow,
                transit=amount if internal and not received else Decimal(0),
            )
        )
    return tuple(result)


def match(book: "Book") -> tuple[Transfer, ...]:
    """Return confirmed movements at this cut in native units, including boundary flows."""
    visible = {e.logical_id for e in book.events if e.data.kind == "transfer"}
    return tuple(
        t
        for t in book.transfer_links
        if t.outgoing_id in visible or t.incoming_id in visible
    )
