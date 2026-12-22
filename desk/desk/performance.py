"""Statement-sampled investment returns. All NAV samples are post-flow.

Only a reconciled sample at the exact signed flow boundary, on the same
valuation basis, also establishes pre-flow NAV. No interpolation or daily
performance is implied. T8 flows are cumulative, not per-sample deltas.
"""

import itertools
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from desk.db import ID
from desk.imports import Amount, Positive
from desk.income import Income, rolling_income, window_start
from desk.journal import Book, Event
from desk.lots import Inventory, inventory
from desk.scope import Instrument, Mandate, Text
from desk.transfers import match
from desk.valuation import FX, Benchmark, Flow, Observation, Price, Valuation

ZERO = Decimal(0)
ONE = Decimal(1)
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Stream = Literal["capital", "income", "costs"]
BenchmarkRole = Literal["portfolio", "active"]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class IntervalReview(_Record):
    account_id: ID
    document_id: ID
    locator: Text
    stream: Stream
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    complete: Literal[True]
    revision: int
    digest: Digest


class Distribution(_Record):
    at: AwareDatetime
    aud_per_unit: Amount = Field(ge=0)


class BenchmarkTerms(_Record):
    """Reviewed investable lots; residual AUD cash; reinvest dated AUD payouts.

    Election evidence covers the passive instrument, lot increment and all-in
    proportional dealing and FX costs. A separate evidenced schedule covers
    the exact interval, even when empty. No synthetic distribution yield.
    """

    instrument_id: ID
    scope: tuple[ID, ...]
    mandate_revision: int = Field(gt=0)
    elected_at: AwareDatetime
    election_digest: Digest
    election_locator: Text
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    lot_size: Positive
    cost_rate: Amount = Field(ge=0, lt=1)
    fx_cost_rate: Amount = Field(ge=0, lt=1)
    distributions: tuple[Distribution, ...]
    distribution_digest: Digest
    distribution_locator: Text
    recorded_revision: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (
            not self.scope
            or len(self.scope) != len(set(self.scope))
            or self.starts_at >= self.ends_at
            or self.cost_rate + self.fx_cost_rate >= ONE
            or any(
                not self.starts_at < d.at <= self.ends_at for d in self.distributions
            )
            or len({d.at for d in self.distributions}) != len(self.distributions)
        ):
            raise ValueError("invalid benchmark assumptions")
        return self


class EventFX(_Record):
    event_id: ID
    observation: Observation


class DistributionQuote(_Record):
    at: AwareDatetime
    benchmark: Benchmark
    observations: tuple[Observation, ...]


class ScoreMandate(Mandate):
    """Frozen report inputs. Ordinary mandates lack comparative evidence."""

    reviews: tuple[IntervalReview, ...] = ()
    terms: tuple[BenchmarkTerms, ...] = ()
    benchmark_breaks: tuple[BenchmarkRole, ...] = ()
    boundary_instruments: tuple[Instrument, ...] = ()
    event_fx: tuple[EventFX, ...] = ()
    payout_quotes: tuple[DistributionQuote, ...] = ()


class Returns(_Record):
    change: Decimal | None = None
    twr: Decimal | None = None
    xirr: Decimal | None = None
    drawdown: Decimal | None = None
    max_drawdown: Decimal | None = None
    reasons: tuple[str, ...] = ()


class Comparison(Returns):
    closing_aud: Decimal
    instrument_id: ID


class Performance(Returns):
    benchmark: Comparison | None = None
    relative_twr: Decimal | None = None
    benchmark_reason: str | None = None


class Scorecard(Performance):
    starts_at: datetime | None
    ends_at: datetime
    sampling: Literal["statement_and_boundary"] = "statement_and_boundary"
    date_only_timing: Literal["exclusive_local_close"] = "exclusive_local_close"
    active: Performance
    income: Income


def _xirr(cash: dict[date, Decimal]) -> tuple[Decimal | None, str | None]:
    dates = sorted(cash)
    if (dates[-1] - dates[0]).days < 365:
        return None, "short_period"
    amounts = [(cash[d], Decimal((d - dates[0]).days) / 365) for d in dates if cash[d]]
    signs = [amount > 0 for amount, _ in amounts]
    if sum(a != b for a, b in itertools.pairwise(signs)) != 1:
        return None, "cash_flow_signs"

    def npv(rate):
        return sum((v / (ONE + rate) ** years for v, years in amounts), ZERO)

    if sum(cash.values(), ZERO) == 0:
        return ZERO, None
    lo, hi = Decimal("-0.999999"), Decimal(100)
    left, right = npv(lo), npv(hi)
    if not left or not right:
        return (lo if not left else hi), None
    if (left > 0) == (right > 0):
        return None, "unbracketed"
    for _ in range(128):
        mid = (lo + hi) / 2
        value = npv(mid)
        if not value or hi - lo <= Decimal("1e-10"):
            return mid, None
        if (value > 0) == (left > 0):
            lo = mid
        else:
            hi = mid
    return None, "nonconvergent"


# TWR uses the boundary instant. XIRR dates timed fills on the same UTC
# calendar as the endpoints and retains source dates for date-only flows.
Flows = tuple[tuple[Event, Decimal], ...]


def _returns(
    samples: dict[datetime, Decimal], flows: Flows, boundary_ok: bool = True
) -> Returns:
    start, end = min(samples), max(samples)
    opening, closing = samples[start], samples[end]
    change = closing - opening - sum((amount for _, amount in flows), ZERO)
    if opening <= 0:
        return Returns(change=change, reasons=("nonpositive_opening",))
    movements = defaultdict(Decimal)
    cash = defaultdict(Decimal)
    cash[start.date()] -= opening
    cash[end.date()] += closing
    for e, amount in flows:
        movements[e.visible_at] += amount
        cash[e.instant.date() if e.instant else e.data.effective_date] -= amount
    irr, why = (
        _xirr(cash) if end - start >= timedelta(days=365) else (None, "short_period")
    )
    reasons = [why] if why else []
    result = Returns(change=change, xirr=irr, reasons=tuple(reasons))
    if not boundary_ok or not movements.keys() <= samples.keys():
        return result.model_copy(update={"reasons": (*reasons, "boundary_missing")})
    index = high = ONE
    worst = drawdown = ZERO
    previous = opening
    for at, nav in samples.items():
        if at == start:
            continue
        if previous <= 0:
            return result.model_copy(
                update={"reasons": (*reasons, "nonpositive_denominator")}
            )
        index *= (nav - movements[at]) / previous
        high = max(high, index)
        drawdown = index / high - ONE
        worst = min(worst, drawdown)
        previous = nav
    return result.model_copy(
        update={"twr": index - ONE, "drawdown": drawdown, "max_drawdown": worst}
    )


def _valid(obs: Observation, at: datetime, point: Valuation, mandate: Mandate) -> bool:
    m = obs.mark
    cap = mandate.source_validity_days
    return (
        obs.revision <= point.cut.known_revision
        and m.effective_at <= at <= m.valid_until
        and m.available_at <= point.cut.as_of
        and (
            cap is None
            or at - m.effective_at <= timedelta(days=min(cap, timedelta.max.days))
        )
    )


def _quote(
    at: datetime, point: Valuation, key: ID, mandate: ScoreMandate
) -> tuple[Decimal, bool] | None:
    if at == point.cut.as_of:
        quotes = [b for b in point.benchmarks if b.instrument_id == key]
        observations = point.observations
    else:
        # A payout between statement samples still needs its own eligible
        # reinvestment price, never the next portfolio statement's price.
        ticks = [
            q
            for q in mandate.payout_quotes
            if q.at == at and q.benchmark.instrument_id == key
        ]
        if len(ticks) != 1:
            return None
        quotes = [ticks[0].benchmark]
        observations = ticks[0].observations
    marks = [
        o.mark
        for o in observations
        if isinstance(o.mark, Price)
        and o.mark.instrument_id == key
        and _valid(o, at, point, mandate)
    ]
    if (
        len(quotes) != 1
        or quotes[0].reason
        or not marks
        or not (price := quotes[0].unit_aud)
        or price < 0
    ):
        return None
    foreign = marks[0].currency != "AUD"
    if foreign and not any(
        isinstance(o.mark, FX) and _valid(o, at, point, mandate) for o in observations
    ):
        return None
    return price, foreign


def _passive(
    points: tuple[Valuation, ...],
    flows: Flows,
    terms: BenchmarkTerms,
    mandate: ScoreMandate,
) -> Comparison | None:
    payouts = {d.at: d.aud_per_unit for d in terms.distributions}
    actual = {p.cut.as_of: p for p in points}
    movement = defaultdict(Decimal)
    for e, amount in flows:
        movement[e.visible_at] += amount
    start = points[0].cut.as_of
    cash = points[0].nav_aud
    samples = {start: cash}
    units = ZERO
    for at in sorted(actual.keys() | payouts.keys()):
        quote = _quote(at, actual.get(at, points[-1]), terms.instrument_id, mandate)
        if not quote:
            return None
        price, foreign = quote
        if at == start or at in movement or at in payouts:
            cash += movement[at] + units * payouts.get(at, ZERO)
            rate = terms.cost_rate + (terms.fx_cost_rate if foreign else ZERO)
            cost = price * terms.lot_size * (ONE + rate if cash >= 0 else ONE - rate)
            order = (cash / cost).to_integral_value(rounding=ROUND_FLOOR)
            cash -= order * cost
            units += order * terms.lot_size
            if units < 0 or cash < 0:
                return None
        if at != start and at in actual:
            samples[at] = units * price + cash
    result = _returns(samples, flows)
    if result.twr is None:
        return None
    return Comparison(
        **result.model_dump(),
        closing_aud=samples[points[-1].cut.as_of],
        instrument_id=terms.instrument_id,
    )


def _performance(
    points: tuple[Valuation, ...],
    flows: Flows,
    mandate: ScoreMandate,
    role: BenchmarkRole,
    boundary_ok: bool = True,
) -> Performance:
    result = _returns({p.cut.as_of: p.nav_aud for p in points}, flows, boundary_ok)
    if role in mandate.benchmark_breaks:
        return Performance(
            **result.model_dump(), benchmark_reason="benchmark_mandate_discontinuous"
        )
    key = (
        mandate.portfolio_benchmark_id
        if role == "portfolio"
        else mandate.active_benchmark_id
    )
    start, end = points[0].cut, points[-1].cut
    elected = [
        t
        for t in mandate.terms
        if t.instrument_id == key
        and t.elected_at < start.as_of
        and t.starts_at == start.as_of
        and t.ends_at == end.as_of
        and set(t.scope) == set(end.scope)
        and t.mandate_revision <= start.known_revision
        and (t.recorded_revision is None or t.recorded_revision <= start.known_revision)
    ]
    if result.twr is not None and len(elected) == 1:
        benchmark = _passive(points, flows, elected[0], mandate)
        if benchmark:
            return Performance(
                **result.model_dump(),
                benchmark=benchmark,
                relative_twr=result.twr - benchmark.twr,
            )
    return Performance(
        **result.model_dump(), benchmark_reason="benchmark_inputs_incomplete"
    )


def _covered(
    points: tuple[Valuation, ...],
    mandate: ScoreMandate,
    start: datetime,
    streams: tuple[Stream, ...],
) -> bool:
    end = points[-1].cut
    if not end.scope or points[0].cut.as_of > start:
        return False
    for p in points:
        if p.cut.as_of < start:
            continue
        r = p.reconciliation
        if (
            r.cut != p.cut
            or set(r.verified_accounts) != set(end.scope)
            or r.excluded
            or {s.account_id for s in r.statuses if s.eligible} != set(end.scope)
            or any(
                d.action == "exclude"
                and d.starts_at <= end.as_of
                and d.ends_at >= start
                for d in r.decisions
            )
        ):
            return False
    for account in end.scope:
        if all(
            any(
                s.account_id == account and s.history == "verified" and s.eligible
                for s in p.reconciliation.statuses
            )
            for p in points
        ):
            continue
        for stream in streams:
            through = start
            for review in sorted(mandate.reviews, key=lambda r: r.starts_at):
                if (
                    review.stream == stream
                    and review.account_id == account
                    and review.revision <= end.known_revision
                    and review.starts_at <= through
                ):
                    through = max(through, review.ends_at)
            if through < end.as_of:
                return False
    return True


def _statement(
    sample: Valuation, event: Event, commodity: str | ID | None = None
) -> bool:
    return any(
        c.account_id == event.account_id
        and (
            event.instant is not None
            or (c.statement_date == event.data.effective_date and c.zone == event.zone)
        )
        and c.control_id
        and c.statement_at == sample.cut.as_of
        and (commodity is None or c.commodity == commodity)
        and c.basis not in ("available", "pending")
        and not c.reason
        for c in sample.reconciliation.checks
    )


def _boundary_mark(
    sample: Valuation, commodity: str | ID, mandate: Mandate
) -> Price | FX | None:
    # Cumulative flow citations can include several quotes. As in T8, apply
    # visible corrections before testing validity, even on a shortened deadline.
    current: dict[datetime, Observation] = {}
    for o in sample.observations:
        m = o.mark
        if not (
            (isinstance(m, Price) and m.instrument_id == commodity)
            or (isinstance(m, FX) and m.currency == commodity)
        ):
            continue
        if o.revision > sample.cut.known_revision or m.available_at > sample.cut.as_of:
            continue
        prior = current.get(m.effective_at)
        if prior is None or prior.revision < o.revision:
            current[m.effective_at] = o
    latest = max(
        (o for o in current.values() if _valid(o, sample.cut.as_of, sample, mandate)),
        key=lambda o: o.mark.effective_at,
        default=None,
    )
    return latest.mark if latest else None


def _same_basis(
    sample: Valuation,
    event: Event,
    flow: Flow,
    points: tuple[Valuation, ...],
    mandate: ScoreMandate,
) -> bool:
    if not _statement(
        sample, event, flow.commodity if flow.kind != "award" else event.instrument_id
    ):
        return False
    if [f for f in sample.flows if f.event_id == flow.event_id] != [flow]:
        return False
    amount = flow.amount
    currency = flow.commodity
    if not isinstance(currency, str):
        instruments = {
            pos.instrument
            for p in points
            for pos in p.positions
            if pos.instrument.id == currency
        }
        instruments.update(i for i in mandate.boundary_instruments if i.id == currency)
        if len(instruments) != 1:
            return False
        (instrument,) = instruments
        price = _boundary_mark(sample, currency, mandate)
        if (
            not isinstance(price, Price)
            or price.currency != instrument.quote_currency
            or price.quote_unit != instrument.quote_unit
        ):
            return False
        amount = amount * price.price * instrument.multiplier
        currency = price.currency
    if currency == "AUD":
        return amount == flow.aud
    fx = _boundary_mark(sample, currency, mandate)
    return isinstance(fx, FX) and amount * fx.aud_per_unit == flow.aud


def _unambiguous(e: Event, book: Book, cash_ids: set[ID]) -> bool:
    # A date-only boundary is a close convention, not an invented execution.
    # Coalesce only external cash legs of this same exclusive local day.
    for other in book.events:
        if (
            other == e
            or other.visible_at <= e.earliest
            or other.earliest > e.visible_at
        ):
            continue
        if other.earliest == e.visible_at and not other.instant:
            continue
        if (
            e.earliest == other.earliest
            and e.visible_at == other.visible_at
            and e.data.currency
            and other.data.currency
            and e.data.kind != "award"
            and other.data.kind != "award"
            and other.logical_id in cash_ids
        ):
            continue
        if other.data.kind not in ("classification", "basis_adjustment"):
            return False
    return True


def _capital(
    points: tuple[Valuation, ...], book: Book, mandate: ScoreMandate
) -> Performance:
    start = points[0].cut.as_of
    boundary = {
        i: t for t in match(book) if t.flow for i in (t.incoming_id, t.outgoing_id)
    }
    flows = []
    good = True
    for e in book.events:
        if e.visible_at <= start:
            continue
        d = e.data
        transfer = boundary.get(e.logical_id)
        if (
            not transfer
            and d.kind not in ("deposit", "withdrawal")
            and not (d.kind == "award" and d.details.action == "delivery")
        ):
            continue
        amount = transfer.flow if transfer else d.gross
        commodity = transfer.commodity if transfer else d.currency
        observed = [f for f in points[-1].flows if f.event_id == e.logical_id]
        if len(observed) != 1 or e.earliest < start:
            return Performance(reasons=("flow_unproven",))
        f = observed[0]
        if (
            f.kind != d.kind
            or f.account_id != e.account_id
            or f.effective_date != d.effective_date
            or f.visible_at != e.visible_at
            or f.reason
            or f.aud is None
            or amount is None
            or f.amount != amount
            or commodity != f.commodity
            or (commodity == "AUD" and amount != f.aud)
        ):
            return Performance(reasons=("flow_unproven",))
        sample = next((p for p in points if p.cut.as_of == e.visible_at), None)
        if not sample or not _same_basis(sample, e, f, points, mandate):
            good = False
        flows.append((e, f.aud))
    if {f.event_id for f in points[-1].flows if f.visible_at > start} != {
        e.logical_id for e, _ in flows
    }:
        return Performance(reasons=("flow_unproven",))
    cash_ids = {e.logical_id for e, _ in flows}
    good = good and all(_unambiguous(e, book, cash_ids) for e, _ in flows)
    return _performance(points, tuple(flows), mandate, "portfolio", good)


def _active(
    points: tuple[Valuation, ...],
    book: Book,
    parcels: Inventory,
    rates: dict[ID, Decimal],
    mandate: ScoreMandate,
) -> Performance:
    """Securities only: trades and net payouts cross the sleeve, not settlements."""
    keys = {}
    samples = []
    for p in points:
        total = ZERO
        for pos in p.positions:
            key = pos.account_id, pos.instrument.id
            if (
                pos.sleeve == "unknown"
                or keys.setdefault(key, pos.sleeve) != pos.sleeve
            ):
                return Performance(reasons=("sleeve_unproven",))
            if pos.sleeve == "active":
                total += pos.aud
        samples.append(p.model_copy(update={"nav_aud": total}))
    if samples[0].nav_aud <= 0:
        return Performance(reasons=("active_opening_missing",))
    payments = {p.id: p for p in parcels.income}
    events = {e.logical_id: e for e in book.events}
    opening_drps = {
        p.drp_id
        for p in parcels.income
        if p.drp_id and events[p.id].visible_at <= points[0].cut.as_of
    }
    flows = []
    for e in book.events:
        d = e.data
        if (
            e.visible_at <= points[0].cut.as_of
            or not e.instrument_id
            or d.kind
            not in ("buy", "sell", "dividend", "distribution", "transfer", "drp")
        ):
            continue
        sleeve = keys.get((e.account_id, e.instrument_id))
        if not sleeve:
            return Performance(reasons=("sleeve_unproven",))
        if sleeve != "active":
            continue
        if d.kind == "transfer":
            pair = next(
                (
                    t
                    for t in match(book)
                    if e.logical_id in (t.outgoing_id, t.incoming_id)
                ),
                None,
            )
            if (
                not pair
                or pair.flow
                or any(
                    keys.get((i, e.instrument_id)) != "active"
                    for i in (pair.source_id, pair.target_id)
                )
            ):
                return Performance(reasons=("sleeve_transfer_unproven",))
            continue
        if d.kind == "drp":
            if e.logical_id in opening_drps:
                return Performance(reasons=("drp_dates_differ",))
            continue
        if e.logical_id in payments:
            payment = payments[e.logical_id]
            if payment.drp_id and events[payment.drp_id].visible_at != e.visible_at:
                return Performance(reasons=("drp_dates_differ",))
            amount = -payment.net_cash
        else:
            amount = -d.gross + d.fee
        if amount:
            if e.logical_id not in rates or e.earliest < points[0].cut.as_of:
                return Performance(reasons=("sleeve_flow_unknown",))
            flows.append((e, amount * rates[e.logical_id]))
    by_date = {p.cut.as_of: p for p in samples}
    good = all(
        e.visible_at in by_date
        and _statement(by_date[e.visible_at], e)
        and (e.instant is not None or _unambiguous(e, book, set()))
        for e, _ in flows
    )
    return _performance(tuple(samples), tuple(flows), mandate, "active", good)


def score(points: tuple[Valuation, ...], book: Book, mandate: Mandate) -> Scorecard:
    if not points or points[-1].cut != book.cut:
        raise ValueError("expected a closing valuation at book cut")
    with localcontext(prec=80, rounding=ROUND_HALF_EVEN):
        policy = (
            mandate
            if isinstance(mandate, ScoreMandate)
            else ScoreMandate(**mandate.model_dump())
        )
        start = points[0].cut.as_of
        end = book.cut.as_of
        if any(
            p.cut.scope != book.cut.scope
            or p.cut.known_revision != book.cut.known_revision
            for p in points
        ) or any(a.cut.as_of >= b.cut.as_of for a, b in itertools.pairwise(points)):
            raise ValueError("expected ordered samples at a common scope and revision")
        rates = {}
        for e in book.events:
            if e.data.currency == "AUD":
                rates[e.logical_id] = ONE
            elif e.data.currency == "USD":
                for item in policy.event_fx:
                    o = item.observation
                    if (
                        item.event_id == e.logical_id
                        and isinstance(o.mark, FX)
                        and _valid(o, e.visible_at, points[-1], policy)
                    ):
                        rates[e.logical_id] = o.mark.aud_per_unit
        parcels = inventory(book)
        gaps = {
            g.logical_id
            for g in book.gaps
            if g.reason not in ("pending_adjustment", "selection_missing")
        }
        events = {e.logical_id: e for e in book.events}

        def gap_since(at):
            return any(i not in events or events[i].visible_at > at for i in gaps)

        window = window_start(end)
        complete = not gap_since(window) and _covered(
            points, policy, window, ("capital", "income", "costs")
        )
        income = rolling_income(book, parcels, rates, complete)
        if (
            len(points) < 2
            or gap_since(start)
            or not _covered(points, policy, start, ("capital",))
            or any(p.nav_aud is None or p.exclusions for p in points)
        ):
            portfolio = active = Performance(reasons=("interval_incomplete",))
        else:
            portfolio = _capital(points, book, policy)
            active = (
                _active(points, book, parcels, rates, policy)
                if _covered(points, policy, start, ("income", "costs"))
                else Performance(reasons=("sleeve_interval_incomplete",))
            )
        return Scorecard(
            **portfolio.model_dump(),
            active=active,
            income=income,
            starts_at=start if len(points) > 1 else None,
            ends_at=end,
        )
