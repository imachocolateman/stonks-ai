"""Evidence-backed AUD components at one reconciliation cut, never trading power."""

from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from functools import cache
from typing import Annotated, Literal, Self
from uuid import uuid4

from psycopg import IntegrityError
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from desk import evidence, reconcile
from desk.awards import Restriction
from desk.db import DB, ID, Cut
from desk.imports import Amount, Currency, Positive
from desk.journal import Book, Commodity, replay
from desk.lots import Lot, inventory
from desk.reconcile import Check, Reconciliation
from desk.scope import Instrument, Mandate, Text, next_revision, scope_at
from desk.transfers import match

ZERO = Decimal(0)
ONE = Decimal(1)
FUNDS = ("etf", "fund")
RESTRICTION_ORDER = ("cleared", "unknown", "restricted")


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class _Source(_Record):
    id: ID = Field(default_factory=uuid4)
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    locator: Text
    source: Text
    licence: Text
    effective_at: AwareDatetime
    available_at: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def dated(self) -> Self:
        if self.effective_at.astimezone(UTC) > self.valid_until.astimezone(UTC):
            raise ValueError("invalid validity interval")
        return self


class Price(_Source):
    kind: Literal["price"] = "price"
    instrument_id: ID
    currency: Currency
    quote_unit: Text
    unadjusted: bool
    price: Amount = Field(ge=0)
    zero_confirmed: bool = False
    # Economic exposure requires separate evidence, not just a listing currency.
    exposure_currency: Currency | None = None

    @model_validator(mode="after")
    def validate_price(self) -> Self:
        if not self.unadjusted:
            raise ValueError("adjusted prices cannot be used for NAV")
        if self.zero_confirmed != (self.price == 0):
            raise ValueError("zero price requires explicit confirmation")
        return self


class FX(_Source):
    kind: Literal["fx"] = "fx"
    currency: Literal["USD"]
    aud_per_unit: Positive


class Weight(_Record):
    issuer_id: ID | None
    fraction: Amount
    currency: Currency | None = None

    @model_validator(mode="after")
    def cash_currency(self) -> Self:
        if self.issuer_id is None and self.currency is None:
            raise ValueError("cash constituent requires currency")
        return self


class ConstituentSet(_Source):
    kind: Literal["weights"] = "weights"
    instrument_id: ID
    leveraged: bool
    weights: tuple[Weight, ...]


class Sleeve(_Source):
    kind: Literal["sleeve"] = "sleeve"
    account_id: ID
    instrument_id: ID
    sleeve: Literal["core", "active", "unknown"]


class Netting(_Source):
    """Deductions still due on available cash and, independently, its settled cap.

    An explicit zero certifies nothing further is due on that path. Pending
    debits on the settled path come from the journal, never this assertion.
    """

    kind: Literal["netting"] = "netting"
    account_id: ID
    control_id: ID
    currency: Currency
    remaining_obligations: Amount = Field(ge=0)
    remaining_reserves: Amount = Field(ge=0)
    remaining_settled_reserves: Amount = Field(ge=0)


Mark = Annotated[
    Price | FX | ConstituentSet | Sleeve | Netting, Field(discriminator="kind")
]
_MARK = TypeAdapter(Mark)


class Observation(_Record):
    revision: int
    mark: Mark


def record_marks(
    db: DB, owner_id: ID, expected_revision: int, marks: tuple[Mark, ...]
) -> int:
    """Append reviewed observations referring to originals held by the private store."""
    if not marks:
        raise ValueError("empty observations")
    try:
        with next_revision(db, owner_id, expected_revision) as revision:
            for item in marks:
                mark = _MARK.validate_python(item, strict=True)
                evidence.verify(db, mark.digest)
                if isinstance(mark, (Price, ConstituentSet)):
                    row = db.execute(
                        "SELECT kind,quote_currency,quote_unit FROM instrument WHERE owner_id=%s AND id=%s",
                        (owner_id, mark.instrument_id),
                    ).fetchone()
                    if (
                        not row
                        or (
                            isinstance(mark, Price)
                            and row[1:] != (mark.currency, mark.quote_unit)
                        )
                        or (
                            isinstance(mark, ConstituentSet)
                            and row[0].casefold() not in FUNDS
                        )
                    ):
                        raise ValueError("inconsistent instrument observation")
                data = {
                    "instrument_id": None,
                    "account_id": None,
                    "control_id": None,
                    "currency": None,
                    "owner_id": owner_id,
                    "revision": revision,
                    "payload": Jsonb(mark.model_dump(mode="json")),
                } | mark.model_dump()
                db.execute(
                    """INSERT INTO market_observation
                    (id,owner_id,revision,kind,instrument_id,account_id,control_id,currency,
                     effective_at,available_at,valid_until,digest,payload)
                    VALUES (%(id)s,%(owner_id)s,%(revision)s,%(kind)s,%(instrument_id)s,%(account_id)s,
                        %(control_id)s,%(currency)s,%(effective_at)s,%(available_at)s,%(valid_until)s,%(digest)s,%(payload)s)""",
                    data,
                )
            return revision
    except IntegrityError:
        raise ValueError("unknown or duplicate observation key") from None


class Position(_Record):
    account_id: ID
    lot_id: ID | None
    award_id: ID | None
    instrument: Instrument
    units: Decimal
    restriction: Restriction
    clearance: bool | None
    sleeve: Literal["core", "active", "employee", "unknown"]
    transit: bool
    weights_reason: str | None
    price: Price
    fx: FX | None
    aud: Decimal


class Cash(_Record):
    account_id: ID
    currency: Currency
    settled: Decimal | None
    pending: Decimal
    transit: Decimal
    fx: FX | None
    aud: Decimal
    free: Decimal | None
    shortfall: Decimal | None
    availability_reason: str | None


class Exclusion(_Record):
    account_id: ID
    commodity: Commodity | None = None
    reason: str
    quantity: Decimal | None = None


class Flow(_Record):
    event_id: ID
    account_id: ID
    effective_date: date
    visible_at: datetime
    kind: Literal["deposit", "withdrawal", "transfer", "award"]
    commodity: Commodity
    amount: Decimal | None
    aud: Decimal | None
    reason: str | None


class Benchmark(_Record):
    instrument_id: ID
    unit_aud: Decimal | None
    reason: str | None


class Valuation(_Record):
    cut: Cut
    reconciliation: Reconciliation
    nav_aud: Decimal | None
    free_cash_aud: Decimal | None
    positions: tuple[Position, ...]
    cash: tuple[Cash, ...]
    exclusions: tuple[Exclusion, ...]
    flows: tuple[Flow, ...]
    benchmarks: tuple[Benchmark, ...]
    observations: tuple[Observation, ...]
    sets: tuple[ConstituentSet, ...]


def _policies(
    db: DB, owner: ID | None, book: Book, result: Reconciliation
) -> tuple[
    Mandate | None, dict[ID | None, int | None], dict[tuple[ID, ID], Restriction]
]:
    """UTC elects benchmarks. Holdings also respect every T7 local coverage day."""
    cut = result.cut

    @cache
    def policy(day: date):
        return scope_at(db, owner, day, cut.known_revision) if owner else None

    report_day = cut.as_of.date()
    report = policy(report_day)
    if not report:
        return None, {}, {}
    caps = {None: report.mandate.source_validity_days}
    restrictions = {}
    # Reuse T7's active statement rules, including exclusive local midnight.
    active, _ = reconcile._active_sources(
        reconcile._sources(db, cut), result.decisions, cut.as_of
    )
    for account in result.verified_accounts:
        days = reconcile._coverage_days(book, account, active[account]) | {report_day}
        scopes = [policy(day) for day in days]
        if None in scopes:
            continue
        limits = [s.mandate.source_validity_days for s in scopes]
        caps[account] = min((v for v in limits if v is not None), default=None)
        by_scope = [
            {rule.instrument_id: rule.status for rule in scope.restrictions}
            for scope in scopes
        ]
        for instrument_id in {i for rules in by_scope for i in rules}:
            restrictions[account, instrument_id] = max(
                (rules.get(instrument_id, "unknown") for rules in by_scope),
                key=RESTRICTION_ORDER.index,
            )
    return report.mandate, caps, restrictions


class _Observations:
    """At each effective instant, only the latest available revision may speak."""

    def __init__(
        self, db: DB, owner: ID | None, cut: Cut, caps: dict[ID | None, int | None]
    ):
        self.db = db
        self.caps = caps
        self.cut = cut
        self.used: dict[ID, Observation] = {}
        self.verified: dict[str, bool] = {}
        self.history = {}
        for revision, kind, instrument, account, currency, payload in db.execute(
            """
            SELECT revision,kind,instrument_id,account_id,currency,payload::text
            FROM market_observation WHERE owner_id=%s AND revision<=%s
              AND effective_at<=%s AND available_at<=%s
            ORDER BY effective_at DESC,revision DESC,id""",
            (owner, cut.known_revision, cut.as_of, cut.as_of),
        ):
            mark = _MARK.validate_json(payload)
            key = (kind, instrument or currency, account)
            self.history.setdefault(key, []).append(
                Observation(revision=revision, mark=mark)
            )

    def _find(
        self,
        kind: str,
        commodity: Commodity,
        account: ID | None,
        at: datetime | None,
    ) -> tuple[Observation | None, str | None]:
        at = at or self.cut.as_of
        reason = f"{kind}_missing"
        previous = None
        days = self.caps[account]
        max_age = (
            timedelta.max
            if days is None
            else timedelta(days=min(days, timedelta.max.days))
        )
        key = (kind, commodity, account if kind in ("sleeve", "netting") else None)
        for observation in self.history.get(key, ()):
            m = observation.mark
            instant = m.effective_at.astimezone(UTC)
            # A statement may publish a flow-date mark after the flow but by the cut.
            if instant > at or m.available_at > self.cut.as_of or instant == previous:
                continue
            previous = instant
            if m.valid_until < at or at - instant > max_age:
                reason = f"{kind}_stale"
                continue
            if m.digest not in self.verified:
                try:
                    evidence.verify(self.db, m.digest)
                    self.verified[m.digest] = True
                except (ValueError, OSError):
                    self.verified[m.digest] = False
            if not self.verified[m.digest]:
                return None, f"{kind}_evidence_unavailable"
            return observation, None
        return None, reason

    def _use(self, observation: Observation) -> Mark:
        self.used[observation.mark.id] = observation
        return observation.mark

    def select(
        self,
        kind: str,
        commodity: Commodity,
        account: ID | None = None,
        at: datetime | None = None,
    ) -> tuple[Mark | None, str | None]:
        observation, reason = self._find(kind, commodity, account, at)
        return self._use(observation) if observation else None, reason

    def fx(
        self, currency: Currency, account: ID | None, at: datetime | None = None
    ) -> tuple[FX | None, str | None]:
        if currency == "AUD":
            return None, None
        return self.select("fx", currency, account, at)

    def quote(
        self,
        instrument: Instrument,
        account: ID | None = None,
        at: datetime | None = None,
    ) -> tuple[Price | None, FX | None, str | None]:
        price, reason = self._find("price", instrument.id, account, at)
        if price is None:
            return None, None, reason
        fx, reason = self.fx(instrument.quote_currency, account, at)
        if reason:
            return None, None, reason
        return self._use(price), fx, None


def _rate(fx: FX | None) -> Decimal:
    return fx.aud_per_unit if fx else ONE


def _flows(
    book: Book,
    verified: set[ID],
    instruments: dict[ID, Instrument],
    marks: _Observations,
) -> tuple[Flow, ...]:
    boundary = {
        i: t for t in match(book) if t.flow for i in (t.outgoing_id, t.incoming_id)
    }
    flows = []
    for e in book.events:
        if e.account_id not in verified:
            continue
        d = e.data
        if e.logical_id in boundary:
            t = boundary[e.logical_id]
            commodity, amount = t.commodity, t.flow
        elif d.kind in ("deposit", "withdrawal") or (
            d.kind == "award" and d.details.action == "delivery"
        ):
            commodity, amount = d.currency or e.instrument_id, d.gross
        else:
            continue
        aud = None
        if amount is None:
            reason = "compensation_value_missing"
        elif isinstance(commodity, str):
            fx, reason = marks.fx(commodity, e.account_id, e.visible_at)
            if not reason:
                aud = amount * _rate(fx)
        else:
            security = instruments[commodity]
            price, fx, reason = marks.quote(security, e.account_id, e.visible_at)
            if not reason:
                aud = amount * price.price * security.multiplier * _rate(fx)
        flows.append(
            Flow(
                event_id=e.logical_id,
                account_id=e.account_id,
                effective_date=d.effective_date,
                visible_at=e.visible_at,
                kind=d.kind,
                commodity=commodity,
                amount=amount,
                aud=aud,
                reason=reason,
            )
        )
    return tuple(flows)


def _spendable(
    book: Book,
    marks: _Observations,
    account: ID,
    currency: Currency,
    settled: Decimal | None,
    rows: list[Check],
) -> tuple[Decimal | None, Decimal | None, str | None]:
    available = [c for c in rows if c.basis == "available"]
    if settled is None or not available or any(c.reason for c in available):
        return None, None, "availability_unknown"
    observation, reason = marks._find("netting", currency, account, None)
    if observation is None:
        return None, None, reason
    note = observation.mark
    # T7 can bridge ledger balances but cannot project a provider's availability.
    cited = next((c for c in available if c.control_id == note.control_id), None)
    if (
        not cited
        or cited.rounding
        or cited.statement_at != note.effective_at
        or cited.statement_at != book.cut.as_of
    ):
        return None, None, "netting_unconfirmed"
    marks._use(observation)
    # A pending sale cannot fund a pending buy. Net only within each fill.
    cap = settled - note.remaining_settled_reserves
    for event in book.events:
        if (
            event.account_id == account
            and event.logical_id in book.pending
            and event.data.currency == currency
        ):
            due = sum(
                (p.delta for p in event.postings if p.compartment == "unsettled"), ZERO
            )
            cap += min(ZERO, due)
    net = min(cited.actual - note.remaining_obligations - note.remaining_reserves, cap)
    return max(ZERO, net), max(ZERO, -net), None


def _cash(
    book: Book,
    result: Reconciliation,
    verified: set[ID],
    marks: _Observations,
    exclusions: list[Exclusion],
) -> tuple[Cash, ...]:
    checks = {}
    for c in result.checks:
        if c.dimension == "cash" and c.account_id in verified:
            checks.setdefault((c.account_id, c.commodity), []).append(c)
    transit = {}
    for t in match(book):
        if (
            t.transit
            and t.source_id in verified
            and t.target_id in verified
            and isinstance(t.commodity, str)
        ):
            key = t.source_id, t.commodity
            transit[key] = transit.get(key, ZERO) + t.transit
    cash = []
    for account, currency in sorted(checks.keys() | transit.keys()):
        rows = checks.get((account, currency), [])
        settled = book.balance("settled", currency, account)
        pending = book.balance("unsettled", currency, account)
        if settled is None and pending is not None:
            # T7 alone can prove the explicit settled zero for a pending-only fill.
            settled = next(
                (r.projected for r in rows if r.basis == "settled" and not r.reason),
                None,
            )
        moving = transit.get((account, currency), ZERO)
        if settled is None and not moving:
            # Available is not a ledger balance, nor proof of a zero pocket.
            exclusions.append(
                Exclusion(
                    account_id=account, commodity=currency, reason="settled_unknown"
                )
            )
            continue
        total = (settled or ZERO) + (pending or ZERO) + moving
        fx, reason = marks.fx(currency, account)
        if reason:
            exclusions.append(
                Exclusion(
                    account_id=account,
                    commodity=currency,
                    quantity=total,
                    reason=reason,
                )
            )
            continue
        free, shortfall, why = _spendable(book, marks, account, currency, settled, rows)
        cash.append(
            Cash(
                account_id=account,
                currency=currency,
                settled=settled,
                pending=pending or ZERO,
                transit=moving,
                fx=fx,
                aud=total * _rate(fx),
                free=free,
                shortfall=shortfall,
                availability_reason=why,
            )
        )
    return tuple(cash)


def value(db: DB, result: Reconciliation) -> Valuation:
    with localcontext(prec=80, rounding=ROUND_HALF_EVEN):
        return _value(db, result)


def _value(db: DB, result: Reconciliation) -> Valuation:
    cut = result.cut
    row = db.execute("SELECT id FROM owner").fetchone()
    owner = row[0] if row else None
    book = replay(db, cut)
    mandate, caps, restrictions = _policies(db, owner, book, result)
    marks = _Observations(db, owner, cut, caps)
    with db.cursor(row_factory=dict_row) as cursor:
        instruments = {
            r["id"]: Instrument(**r)
            for r in cursor.execute(
                """
            SELECT id,issuer_id,security_class,kind,quote_currency,quote_unit,multiplier
            FROM instrument WHERE owner_id=%s AND revision<=%s""",
                (owner, cut.known_revision),
            )
        }
    parcels = inventory(book)
    verified = set(result.verified_accounts) & caps.keys()
    exclusions = [
        Exclusion(account_id=account, reason="reconciliation_excluded")
        for account in result.excluded
    ]
    exclusions.extend(
        Exclusion(account_id=account, reason="policy_missing")
        for account in result.verified_accounts
        if account not in verified
    )
    positions = []
    sets = {}
    by_lot = {lot.id: lot for lot in parcels.lots}
    # An unresolved sale still leaves proved units, but not a proved parcel allocation.
    for lot in (*parcels.lots, *parcels.transit, *parcels.unresolved):
        if lot.account_id not in verified or not lot.units:
            continue
        security = instruments[lot.instrument_id]
        price, fx, reason = marks.quote(security, lot.account_id)
        if reason:
            exclusions.append(
                Exclusion(
                    account_id=lot.account_id,
                    commodity=lot.instrument_id,
                    reason=reason,
                    quantity=lot.units,
                )
            )
            continue
        weights_reason = None
        if security.kind.casefold() in FUNDS:
            weights, weights_reason = marks.select(
                "weights", security.id, lot.account_id
            )
            if weights:
                sets[security.id] = weights
        restriction = restrictions.get((lot.account_id, security.id), "unknown")
        if isinstance(lot, Lot):
            lot_id = lot.id
            members = (lot,)
        else:
            # Preserve only facts shared by every possible remaining parcel.
            lot_id = None
            members = tuple(by_lot[i] for i in lot.lot_ids)
        award_id = clearance = None
        if any(p.award_id for p in members):
            origins = {p.award_id for p in members}
            if len(origins) == 1:
                award_id = origins.pop()
            sleeve = "employee" if all(p.award_id for p in members) else "unknown"
            statuses = {p.restriction or "unknown" for p in members}
            lot_status = statuses.pop() if len(statuses) == 1 else "unknown"
            restriction = max(restriction, lot_status, key=RESTRICTION_ORDER.index)
            clearances = {p.clearance for p in members}
            if len(clearances) == 1:
                clearance = clearances.pop()
        else:
            assignment, _ = marks.select("sleeve", security.id, lot.account_id)
            sleeve = assignment.sleeve if assignment else "unknown"
        positions.append(
            Position(
                account_id=lot.account_id,
                lot_id=lot_id,
                award_id=award_id,
                instrument=security,
                units=lot.units,
                restriction=restriction,
                clearance=clearance,
                sleeve=sleeve,
                transit=lot in parcels.transit,
                weights_reason=weights_reason,
                price=price,
                fx=fx,
                aud=lot.units * price.price * security.multiplier * _rate(fx),
            )
        )
    cash = _cash(book, result, verified, marks, exclusions)
    total = (
        sum((p.aud for p in (*positions, *cash)), ZERO) if positions or cash else None
    )
    free = None
    if (
        cash
        and all(c.free is not None for c in cash)
        and not any(isinstance(e.commodity, str) for e in exclusions)
    ):
        free = sum((c.free * _rate(c.fx) for c in cash), ZERO)
    benchmarks = []
    if mandate:
        for key in dict.fromkeys(
            (mandate.portfolio_benchmark_id, mandate.active_benchmark_id)
        ):
            if key:
                security = instruments[key]
                price, fx, reason = marks.quote(security)
                unit = None if reason else price.price * security.multiplier * _rate(fx)
                benchmarks.append(
                    Benchmark(instrument_id=key, unit_aud=unit, reason=reason)
                )
    flows = _flows(book, verified, instruments, marks)
    return Valuation(
        cut=cut,
        reconciliation=result,
        nav_aud=total,
        free_cash_aud=free,
        positions=tuple(positions),
        cash=cash,
        exclusions=tuple(exclusions),
        flows=flows,
        benchmarks=tuple(benchmarks),
        observations=tuple(marks.used.values()),
        sets=tuple(sets.values()),
    )
