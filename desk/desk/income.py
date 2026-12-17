"""Economic income in (one calendar year ago, cut], not tax or spendability."""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from desk.db import ID
from desk.journal import Book
from desk.lots import Inventory

ZERO = Decimal(0)


class Income(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )
    starts_at: datetime
    ends_at: datetime
    # Observed subtotals, not whole-window estimates. Null on missing FX.
    gross: Decimal | None
    withheld: Decimal | None
    reinvested: Decimal | None
    liquid: Decimal | None
    franking: Decimal | None
    franking_reason: str | None
    returned_capital: Decimal | None
    realised: Decimal | None
    costs: Decimal | None
    pre_tax: Decimal | None
    reasons: tuple[str, ...]
    after_tax: None = None
    goal_pct: None = None
    tax_reason: str = "matching_tax_snapshot_unavailable"


def window_start(at: datetime) -> datetime:
    try:
        return at.replace(year=at.year - 1)
    except ValueError:  # Leap day has no anniversary in the preceding year.
        return at.replace(year=at.year - 1, day=28)


def rolling_income(
    book: Book, parcels: Inventory, rates: dict[ID, Decimal], complete: bool
) -> Income:
    end = book.cut.as_of
    start = window_start(end)
    reasons = set() if complete else {"interval_incomplete"}
    payments = {p.id: p for p in parcels.income}
    sales = {s.id: s for s in parcels.sales}
    by_id = {e.logical_id: e for e in book.events}
    gross = withheld = reinvested = liquid = franking = returned = realised = costs = (
        ZERO
    )
    missing = set()
    observed = set()
    if any(g.reason == "pending_adjustment" for g in book.gaps):
        reasons.add("pending_adjustment")
    for e in book.events:
        if e.visible_at <= start:
            continue
        d = e.data
        if d.kind not in (
            "interest",
            "distribution",
            "dividend",
            "sell",
            "fx",
            "fee",
            "drp",
        ):
            continue
        if e.earliest < start or e.visible_at > end:
            reasons.add("ambiguous_boundary")
            continue
        rate = rates.get(e.logical_id)
        if e.logical_id in payments:
            p = payments[e.logical_id]
            # T5 links one current version per component. Never add an annual
            # attribution to cash, or infer a distribution is wholly income.
            parts = {c.data.details.component: c.data.gross for c in p.classifications}
            capital = parts.get("return_of_capital", ZERO)
            if (
                (d.kind == "distribution" and not parts)
                or parts.keys() - {"return_of_capital"}
                or not ZERO <= capital <= p.gross
            ):
                reasons.add("classification_unknown")
                missing.add("capital")
            if rate is None:
                missing.add("payment")
                continue
            observed.add("payment")
            gross += p.gross * rate
            withheld += p.withheld * rate
            returned += capital * rate
            if p.franking is not None:
                franking += p.franking * rate
            elif d.kind != "interest":
                missing.add("franking")
            if p.drp_id and by_id[p.drp_id].visible_at != e.visible_at:
                reasons.add("drp_dates_differ")
            reinvested += p.reinvested * rate
            liquid += p.net_cash * rate
        elif d.kind == "sell":
            sale = sales[e.logical_id]
            if sale.basis_aud is None or sale.basis_reason:
                reasons.add("basis_unknown")
                missing.add("basis")
            elif rate is None:
                missing.add("sale")
            else:
                observed.add("sale")
                realised += sale.proceeds * rate - sale.basis_aud
        elif d.kind in ("fee", "fx"):
            # Acquisition and disposal fees are already in T5 basis/proceeds.
            cost = -d.gross if d.kind == "fee" else d.fee
            if cost and rate is None:
                missing.add("cost")
            elif cost:
                costs += cost * rate
        elif d.kind == "drp" and any(
            p.drp_id == e.logical_id and by_id[p.id].visible_at <= start
            for p in payments.values()
        ):
            reasons.add("drp_dates_differ")
    if missing & {"payment", "sale", "cost"}:
        reasons.add("dated_fx_missing")
    if not complete:
        missing.update({"payment", "sale"} - observed)
    paid = "payment" not in missing
    return Income(
        starts_at=start,
        ends_at=end,
        gross=gross if paid else None,
        withheld=withheld if paid else None,
        reinvested=reinvested if paid else None,
        liquid=liquid if paid else None,
        franking=franking if paid and "franking" not in missing else None,
        franking_reason=None
        if paid and "franking" not in missing
        else "franking_unavailable",
        returned_capital=returned if paid and "capital" not in missing else None,
        realised=None if missing & {"basis", "sale"} else realised,
        costs=None if "cost" in missing or (not complete and not costs) else costs,
        pre_tax=None if reasons else gross - returned + realised - costs,
        reasons=tuple(sorted(reasons)),
    )
