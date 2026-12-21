"""Owner-entered cash commitments, not a dispatcher or a trading ledger."""

from datetime import UTC, date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Literal, Self

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from desk import evidence
from desk.db import DB, ID
from desk.imports import Amount, Currency
from desk.scope import Text, next_revision, scope_at
from desk.valuation import FX


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class Spend(_Record):
    """One charge, not a recurrence rule. Amount is before tax, both in native units."""

    obligation_id: ID
    charged_on: date
    category: Literal["service", "infrastructure", "trading"]
    provider: Text
    status: Literal["fixed", "estimate", "bill"]
    term: Literal["monthly", "annual"] = "monthly"
    renews_on: date | None = None
    currency: Currency
    amount: Amount | None = Field(ge=0)
    tax: Amount | None = Field(ge=0)
    price_version: Text | None
    fx_id: ID | None = None

    @model_validator(mode="after")
    def terms(self) -> Self:
        if self.renews_on and self.renews_on <= self.charged_on:
            raise ValueError("renewal must follow the charge")
        if self.currency == "AUD" and self.fx_id:
            raise ValueError("domestic charge cannot have FX")
        return self


class Line(_Record):
    id: ID
    replaces: ID | None
    spend: Spend
    gross: Decimal | None
    aud: Decimal | None
    reason: str | None
    cash_month: bool
    amortised: Decimal | None


class Totals(_Record):
    """Cash figures are known subtotals when unknown_cash is true."""

    committed: Decimal
    billed: Decimal
    projected: Decimal
    unknown_cash: bool
    unknown_price: bool
    amortised: Decimal | None


class Renewal(_Record):
    obligation_id: ID
    provider: str
    category: str
    due_on: date


class Budget(_Record):
    month: date
    policy_date: date
    target: Decimal | None
    ceiling: Decimal | None
    service: Totals
    infrastructure: Totals
    trading: Totals
    lines: tuple[Line, ...]
    renewals: tuple[Renewal, ...]
    above_target: bool | None
    exhausted: bool | None
    clear: bool


def record_spend(db: DB, owner_id: ID, expected_revision: int, spend: Spend) -> int:
    """Retry by owner, obligation, month and phase, even after bill arrival."""
    spend = Spend.model_validate(spend)
    period = spend.charged_on.replace(day=1)
    billed = spend.status == "bill"
    payload = spend.model_dump(mode="json")
    with db.transaction():
        db.execute("SELECT id FROM owner WHERE id=%s FOR UPDATE", (owner_id,))
        replaces = None
        for key, revision, phase, prior in db.execute(
            """SELECT id,revision,billed,payload FROM spend
               WHERE owner_id=%s AND obligation_id=%s AND period=%s
               ORDER BY (billed=%s) DESC LIMIT 1""",
            (owner_id, spend.obligation_id, period, billed),
        ):
            if phase == billed:
                if prior != payload:
                    raise ValueError("conflicting charge")
                return revision
            if billed:
                if any(
                    prior[k] != payload[k]
                    for k in ("provider", "category", "currency", "term")
                ):
                    raise ValueError("bill does not match reservation")
                replaces = key
            else:
                raise ValueError("charge already billed")
        with next_revision(db, owner_id, expected_revision) as revision:
            if (
                spend.fx_id
                and not db.execute(
                    "SELECT id FROM market_observation WHERE owner_id=%s AND id=%s AND kind='fx'",
                    (owner_id, spend.fx_id),
                ).fetchone()
            ):
                raise ValueError("unknown FX reference")
            db.execute(
                """INSERT INTO spend(owner_id,revision,obligation_id,period,billed,replaces,fx_id,payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    owner_id,
                    revision,
                    spend.obligation_id,
                    period,
                    billed,
                    replaces,
                    spend.fx_id,
                    Jsonb(payload),
                ),
            )
            return revision


def _price(
    db: DB, owner: ID, charge: Spend, gross: Decimal | None, validity: int | None
) -> tuple[Decimal | None, str | None]:
    if gross is None or charge.price_version is None:
        return None, "price_unknown"
    if charge.currency == "AUD":
        return gross, None
    if not charge.fx_id:
        return None, "fx_missing"
    row = db.execute(
        """SELECT m.payload::text FROM market_observation m
        WHERE m.owner_id=%s AND m.id=%s AND m.kind='fx' AND NOT EXISTS (
          SELECT FROM market_observation n WHERE n.owner_id=m.owner_id AND n.kind=m.kind
          AND n.currency=m.currency AND n.effective_at=m.effective_at AND n.revision>m.revision)""",
        (owner, charge.fx_id),
    ).fetchone()
    if not row:
        return None, "fx_superseded"
    fx = FX.model_validate_json(row[0])
    day = charge.charged_on
    age = (day - fx.effective_at.astimezone(UTC).date()).days
    if (
        validity is None
        or not 0 <= age <= validity
        or fx.available_at.astimezone(UTC).date() > day
        or fx.valid_until.astimezone(UTC).date() < day
    ):
        return None, "fx_out_of_date"
    try:
        evidence.verify(db, fx.digest)
    except (OSError, ValueError):
        return None, "fx_evidence_unavailable"
    return gross * fx.aud_per_unit, None


def _totals(lines: list[Line], category: str) -> Totals:
    zero = Decimal(0)
    cash = [
        line for line in lines if line.spend.category == category and line.cash_month
    ]
    known = [line for line in cash if line.aud is not None]
    billed = sum((line.aud for line in known if line.spend.status == "bill"), zero)
    projected = sum((line.aud for line in known if line.spend.status != "bill"), zero)
    shares = [line.amortised for line in lines if line.spend.category == category]
    return Totals(
        committed=billed + projected,
        billed=billed,
        projected=projected,
        unknown_cash=len(known) != len(cash),
        unknown_price=None in shares,
        amortised=None if None in shares else sum(shares, zero),
    )


def budget(db: DB, month: date) -> Budget:
    """Monthly cash against limits effective on the supplied UTC policy date."""
    if type(month) is not date:
        raise ValueError("month requires a date")
    policy_date = month
    month = policy_date.replace(day=1)
    with db.transaction(), localcontext(prec=80):
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        row = db.execute("SELECT id,revision FROM owner FOR SHARE").fetchone()
        if not row:
            raise ValueError("missing owner")
        owner, revision = row
        scope = scope_at(db, owner, policy_date, revision)
        target = scope.mandate.monthly_target_aud if scope else None
        ceiling = scope.mandate.monthly_ceiling_aud if scope else None
        lines = []
        renewals = {}
        for key, replaces, period, payload, prior_due in db.execute(
            """SELECT s.id,s.replaces,s.period,s.payload::text,r.payload->>'renews_on'
               FROM spend s LEFT JOIN spend r ON r.id=s.replaces
               WHERE s.owner_id=%s AND s.period<=%s
                 AND NOT EXISTS (SELECT FROM spend b WHERE b.replaces=s.id)
               ORDER BY s.period,s.obligation_id""",
            (owner, month),
        ):
            charge = Spend.model_validate_json(payload)
            due = charge.renews_on or (
                date.fromisoformat(prior_due) if prior_due else None
            )
            if due and due > charge.charged_on:
                renewals[charge.obligation_id] = Renewal(
                    obligation_id=charge.obligation_id,
                    provider=charge.provider,
                    category=charge.category,
                    due_on=due,
                )
            elif (
                charge.obligation_id in renewals
                and charge.charged_on >= renewals[charge.obligation_id].due_on
            ):
                del renewals[charge.obligation_id]
            offset = (month.year - period.year) * 12 + month.month - period.month
            if offset >= (12 if charge.term == "annual" else 1):
                continue
            gross = (
                None
                if charge.amount is None or charge.tax is None
                else charge.amount + charge.tax
            )
            validity = None
            if charge.fx_id:
                at_charge = scope_at(db, owner, charge.charged_on, revision)
                if at_charge:
                    validity = at_charge.mandate.source_validity_days
            aud, reason = _price(db, owner, charge, gross, validity)
            share = aud
            if charge.term == "annual" and aud is not None:
                part = (aud / 12).quantize(Decimal("1e-18"), rounding=ROUND_HALF_EVEN)
                share = aud - 11 * part if offset == 11 else part
            lines.append(
                Line(
                    id=key,
                    replaces=replaces,
                    spend=charge,
                    gross=gross,
                    aud=aud,
                    reason=reason,
                    cash_month=offset == 0,
                    amortised=share,
                )
            )
        service = _totals(lines, "service")
        above = service.committed > target if target is not None else None
        exhausted = service.committed >= ceiling if ceiling is not None else None
        return Budget(
            month=month,
            policy_date=policy_date,
            target=target,
            ceiling=ceiling,
            service=service,
            infrastructure=_totals(lines, "infrastructure"),
            trading=_totals(lines, "trading"),
            lines=tuple(lines),
            renewals=tuple(
                sorted(renewals.values(), key=lambda r: (r.due_on, r.obligation_id))
            ),
            above_target=above,
            exhausted=exhausted,
            clear=not service.unknown_price and above is False and exhausted is False,
        )
