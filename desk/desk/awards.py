"""Employee evidence by tranche. Only delivery introduces owned units."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict

from desk.db import ID
from desk.journal import Book, Event

Restriction = Literal["unknown", "restricted", "cleared"]


class AwardState(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    account_id: ID
    instrument_id: ID
    plan: str
    grant: str
    tranche: str
    allocated: Decimal | None
    vested: Decimal
    released: Decimal
    delivered: Decimal
    lapsed: Decimal
    withheld: Decimal
    restriction: Restriction
    expiry: date | None
    clearance: bool
    ess_refs: tuple[str, ...]
    tax_point: None = None
    delivery_ids: tuple[ID, ...]
    events: tuple[Event, ...]


def _tranche(events: list[Event]) -> AwardState:
    first = events[0]
    identity = first.data.details
    allocated = expiry = None
    totals = defaultdict(Decimal)
    restriction = "unknown"
    clearance = False
    deliveries = []
    ess = []
    previous = None
    for event in events:
        data = event.data
        d = data.details
        units = data.quantity
        if (
            event.account_id != first.account_id
            or event.instrument_id != first.instrument_id
        ):
            raise ValueError("conflicting award tranche identity")
        if previous and previous.visible_at > event.earliest:
            seq = previous.data.details.sequence
            if (
                previous.zone != event.zone
                or seq is None
                or d.sequence is None
                or seq >= d.sequence
            ):
                raise ValueError("ambiguous award order")
        previous = event
        if d.expiry:
            if expiry and expiry != d.expiry:
                raise ValueError("conflicting award expiry")
            expiry = d.expiry
        if d.ess_ref:
            ess.append(d.ess_ref)
        if d.action == "allocation":
            if event is not first:
                raise ValueError("duplicate or late allocation")
            allocated = units
        elif d.action == "delivery":
            deliveries.append(event.logical_id)
        totals[d.action] += units
        # Vest, release and delivery are overlapping evidence, not additive
        # entitlements. Withheld and lapsed units cannot also be delivered.
        if allocated is not None and (
            max(
                totals["vest"],
                totals["release"],
                totals["delivery"] + totals["withholding"],
            )
            + totals["lapse"]
            > allocated
        ):
            raise ValueError("award exceeds allocation")
        if (
            d.restriction == "cleared"
            and restriction != "cleared"
            and d.action != "release"
        ):
            raise ValueError("restriction needs explicit release")
        # A partial relaxation needs a distinct tranche, not an arbitrary
        # choice of which descendant lots are now unrestricted.
        relaxes = d.action == "clearance" or (
            d.action == "release" and d.restriction == "cleared"
        )
        if relaxes and (
            allocated is None
            or units != allocated - totals["lapse"] - totals["withholding"]
        ):
            raise ValueError("ambiguous partial award restriction")
        if d.restriction != "unknown":
            if d.restriction != restriction:
                clearance = False
            restriction = d.restriction
        if d.action == "clearance":
            clearance = True
    return AwardState(
        account_id=first.account_id,
        instrument_id=first.instrument_id,
        plan=identity.plan,
        grant=identity.grant,
        tranche=identity.tranche,
        allocated=allocated,
        vested=totals["vest"],
        released=totals["release"],
        delivered=totals["delivery"],
        lapsed=totals["lapse"],
        withheld=totals["withholding"],
        restriction=restriction,
        expiry=expiry,
        clearance=clearance,
        ess_refs=tuple(ess),
        delivery_ids=tuple(deliveries),
        events=tuple(events),
    )


def tranche_states(events: tuple[Event, ...]) -> tuple[AwardState, ...]:
    groups = defaultdict(list)
    for event in events:
        if event.data.kind == "award":
            d = event.data.details
            groups[d.plan, d.grant, d.tranche].append(event)
    with localcontext(prec=80):
        return tuple(_tranche(rows) for rows in groups.values())


def awards(book: Book) -> tuple[AwardState, ...]:
    return tranche_states(book.events)
