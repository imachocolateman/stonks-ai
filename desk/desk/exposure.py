"""One-level NAV decomposition and illustrative, non-liquidating stresses."""

from collections import defaultdict
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from desk.db import ID
from desk.imports import Amount, Currency
from desk.lots import proportional
from desk.valuation import FUNDS, ONE, ZERO, ConstituentSet, Position, Valuation


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


Return = Annotated[Amount, Field(ge=-1)]


class ShockSet(_Record):
    broad: Return | None = None
    employer: Return | None = None
    employer_id: ID | None = None
    commodity: Return | None = None
    commodity_ids: tuple[ID, ...] = ()
    usd_aud: Return | None = None
    income_loss_aud: Amount | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def targets(self) -> Self:
        if (self.employer is not None and not self.employer_id) or (
            self.commodity is not None and not self.commodity_ids
        ):
            raise ValueError("targeted shock requires issuer identity")
        return self


class Slice(_Record):
    account_id: ID
    instrument_id: ID | None
    issuer: str
    currency: Currency | None
    quote_currency: Currency
    sleeve: str
    restriction: str
    aud: Decimal
    stressed_aud: Decimal
    local_shock: Literal["employer", "commodity", "broad"] | None
    fx_applied: bool
    reason: str | None


class Bucket(_Record):
    key: str
    aud: Decimal
    fraction: Decimal | None


class Exposure(_Record):
    slices: tuple[Slice, ...]
    by_sleeve: tuple[Bucket, ...]
    by_issuer: tuple[Bucket, ...]
    by_currency: tuple[Bucket, ...]
    by_quote_currency: tuple[Bucket, ...]
    by_restriction: tuple[Bucket, ...]
    stressed_nav_aud: Decimal | None
    unmodelled_aud: Decimal | None
    income_loss_aud: Decimal | None


def _parts(p: Position, weights: ConstituentSet | None):
    if p.instrument.kind.casefold() not in FUNDS:
        yield str(p.instrument.issuer_id), p.price.exposure_currency, p.aud, None
        return
    if p.weights_reason or not weights:
        yield "unknown", None, p.aud, p.weights_reason or "weights_missing"
        return
    total = sum((w.fraction for w in weights.weights), ZERO)
    if weights.leveraged or total > ONE or any(w.fraction < 0 for w in weights.weights):
        yield "unknown", None, p.aud, "invalid_weights"
        return
    remaining = p.aud
    entries = [w for w in weights.weights if w.fraction]
    for index, w in enumerate(entries):
        last = total == ONE and index == len(entries) - 1
        part = (
            remaining if last else min(remaining, proportional(p.aud, w.fraction, ONE))
        )
        yield str(w.issuer_id) if w.issuer_id else "cash", w.currency, part, None
        remaining -= part
    if total < ONE:
        yield "unknown", None, remaining, "unknown_residual"


def _stress(
    shocks: ShockSet,
    issuer: str,
    currency: Currency | None,
    aud: Decimal,
    reason: str | None,
    **identity,
) -> Slice:
    # A targeted local scenario replaces, rather than stacks on, a broader one.
    local = None
    if issuer not in ("unknown", "cash"):
        if shocks.employer is not None and issuer == str(shocks.employer_id):
            local = "employer"
        elif shocks.commodity is not None and any(
            issuer == str(i) for i in shocks.commodity_ids
        ):
            local = "commodity"
        elif shocks.broad is not None:
            local = "broad"
        elif shocks.usd_aud is None or currency != "USD":
            reason = "shock_missing"
    stressed = aud * (ONE + getattr(shocks, local)) if local else aud
    fx = shocks.usd_aud is not None and currency == "USD"
    if fx:
        stressed *= ONE + shocks.usd_aud
    elif shocks.usd_aud is not None and currency is None:
        reason = reason or "currency_unknown"
    return Slice(
        **identity,
        issuer=issuer,
        currency=currency,
        aud=aud,
        stressed_aud=stressed,
        local_shock=local,
        fx_applied=fx,
        reason=reason,
    )


def _buckets(
    slices: list[Slice], field: str, nav: Decimal | None
) -> tuple[Bucket, ...]:
    amounts = defaultdict(Decimal)
    for item in slices:
        amounts[getattr(item, field) or "unknown"] += item.aud
    return tuple(
        Bucket(
            key=k,
            aud=v,
            fraction=proportional(ONE, v, nav) if nav and nav > 0 else None,
        )
        for k, v in sorted(amounts.items())
    )


def expose(
    nav: Valuation, sets: tuple[ConstituentSet, ...], shocks: ShockSet
) -> Exposure:
    """Use only versions admitted and selected at this valuation's knowledge cut."""
    with localcontext(prec=80, rounding=ROUND_HALF_EVEN):
        shocks = ShockSet.model_validate(shocks)
        weights = {s.instrument_id: s for s in nav.sets if s in sets}
        slices = []
        for p in nav.positions:
            key = p.instrument.id
            for issuer, currency, aud, reason in _parts(p, weights.get(key)):
                slices.append(
                    _stress(
                        shocks,
                        issuer,
                        currency,
                        aud,
                        reason,
                        account_id=p.account_id,
                        instrument_id=key,
                        quote_currency=p.instrument.quote_currency,
                        sleeve=p.sleeve,
                        restriction=p.restriction,
                    )
                )
        for cash in nav.cash:
            slices.append(
                _stress(
                    shocks,
                    "cash",
                    cash.currency,
                    cash.aud,
                    None,
                    account_id=cash.account_id,
                    instrument_id=None,
                    quote_currency=cash.currency,
                    sleeve="cash",
                    restriction="cash",
                )
            )
        total = nav.nav_aud
        return Exposure(
            slices=tuple(slices),
            by_sleeve=_buckets(slices, "sleeve", total),
            by_issuer=_buckets(slices, "issuer", total),
            by_currency=_buckets(slices, "currency", total),
            by_quote_currency=_buckets(slices, "quote_currency", total),
            by_restriction=_buckets(slices, "restriction", total),
            stressed_nav_aud=None
            if total is None
            else sum((s.stressed_aud for s in slices), ZERO),
            unmodelled_aud=None
            if total is None
            else sum((s.aud for s in slices if s.reason), ZERO),
            income_loss_aud=shocks.income_loss_aud,
        )
