import csv
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from desk import evidence
from desk.db import Cut
from desk.imports import HEADER, ImportScope, Movement, approve, preview
from desk.income import Income
from desk.journal import Book, Event, Posting, post, replay
from desk.performance import BenchmarkTerms, Distribution, ScoreMandate, score
from desk.reconcile import Check, Reconciliation, Status, reconcile
from desk.reports import pin_review, record_review, record_terms, report
from desk.scope import (
    Account,
    AliasAssignment,
    Instrument,
    Interval,
    Mandate,
    MandateDraft,
    Ownership,
    onboard,
)
from desk.valuation import (
    FX,
    Benchmark,
    Flow,
    Observation,
    Position,
    Price,
    Sleeve,
    Valuation,
    record_marks,
)

DAY = timedelta(days=1)
START = datetime(2024, 1, 1, tzinfo=UTC)
END = datetime(2025, 1, 1, tzinfo=UTC)
ACCOUNT = uuid4()
PASSIVE = uuid4()
EQUITY = Instrument(
    id=uuid4(),
    issuer_id=uuid4(),
    security_class="ordinary",
    kind="equity",
    quote_currency="AUD",
    quote_unit="unit",
    multiplier="1",
)
MANDATE = Mandate(
    residency="unknown",
    income_definition="rolling_12m_after_tax",
    source_validity_days=3,
    review_minutes=None,
    monthly_target_aud=None,
    monthly_ceiling_aud=None,
    portfolio_benchmark_id=PASSIVE,
    active_benchmark_id=PASSIVE,
)


def citation(at):
    return {
        "source": "synthetic",
        "licence": "fixture",
        "locator": "page:1/item:1",
        "digest": "a" * 64,
        "effective_at": at,
        "available_at": at,
        "valid_until": at,
    }


def price(at, key, amount):
    return Price(
        **citation(at),
        instrument_id=key,
        currency="AUD",
        quote_unit="unit",
        unadjusted=True,
        price=str(amount),
    )


def event(
    at,
    kind,
    gross,
    *,
    account=ACCOUNT,
    symbol=None,
    qty=None,
    fee=None,
    currency="AUD",
    zone="UTC",
    ref=None,
    **details,
):
    data = Movement(
        external_id=ref,
        effective_date=details["executed_at"].astimezone(ZoneInfo(zone)).date()
        if "executed_at" in details
        else (at - DAY).date(),
        settlement_date=None,
        instrument_ref="XASX:SYN" if symbol else None,
        quantity=qty,
        currency=currency if gross else None,
        gross=gross,
        fee=fee,
        details={"kind": kind, **details},
    )
    return Event(
        id=uuid4(),
        logical_id=uuid4(),
        account_id=account,
        batch_id=uuid4(),
        group_ref="g",
        revision=2,
        version=1,
        zone=zone,
        locator="line:2",
        instrument_id=symbol,
        data=data,
        postings=(
            Posting(
                compartment="settled",
                commodity=currency,
                delta=data.gross - data.details.withheld,
            ),
        )
        if kind in ("distribution", "dividend")
        else (),
        evidence=(uuid4(),),
    )


def flow(e):
    return Flow(
        event_id=e.logical_id,
        account_id=e.account_id,
        effective_date=e.data.effective_date,
        visible_at=e.visible_at,
        kind=e.data.kind,
        commodity="AUD",
        amount=e.data.gross,
        aud=e.data.gross,
        reason=None,
    )


def point(at, nav, flows=(), *, benchmark=None, active=None, scope=(ACCOUNT,)):
    cut = Cut(as_of=at, known_revision=4, scope=scope)
    result = Reconciliation(
        cut=cut,
        checks=tuple(
            Check(
                account_id=a,
                dimension="cash",
                commodity="AUD",
                basis="trade_date",
                statement_at=at,
                statement_date=(at - DAY).date(),
                zone="UTC",
                control_id=uuid4(),
            )
            for a in scope
        ),
        decisions=(),
        excluded=(),
        verified_accounts=scope,
        coverage="partial",
        statuses=tuple(
            Status(
                account_id=i,
                as_of=at,
                ownership="included",
                quantity="verified",
                cash="verified",
                award="unavailable",
                availability="unavailable",
                history="verified",
                basis="verified",
                reasons=(),
                journal_gaps=(),
                quarantines=(),
                eligible=True,
            )
            for i in scope
        ),
    )
    observations = []
    benchmarks = positions = ()
    if benchmark is not None:
        observations.append(Observation(revision=4, mark=price(at, PASSIVE, benchmark)))
        benchmarks = (
            Benchmark(instrument_id=PASSIVE, unit_aud=D(benchmark), reason=None),
        )
    if active:
        p = price(at, EQUITY.id, active[1])
        assignment = Sleeve(
            **citation(at), account_id=ACCOUNT, instrument_id=EQUITY.id, sleeve="active"
        )
        observations.extend(Observation(revision=4, mark=m) for m in (assignment, p))
        positions = (
            Position(
                account_id=ACCOUNT,
                lot_id=uuid4(),
                award_id=None,
                instrument=EQUITY,
                units=D(active[0]),
                restriction="cleared",
                clearance=None,
                sleeve="active",
                transit=False,
                weights_reason=None,
                price=p,
                fx=None,
                aud=D(active[0]) * p.price,
            ),
        )
    return Valuation(
        cut=cut,
        reconciliation=result,
        nav_aud=D(nav),
        free_cash_aud=None,
        positions=positions,
        cash=(),
        exclusions=(),
        flows=flows,
        benchmarks=benchmarks,
        observations=tuple(observations),
        sets=(),
    )


def run(points, *events, mandate=MANDATE, **changes):
    book = Book(cut=points[-1].cut, events=events, gaps=(), pending=(), **changes)
    return score(points, book, mandate)


@pytest.fixture
def deposit_not_profit_case():
    deposit = event(START + 10 * DAY, "deposit", "100")
    flows = (flow(deposit),)
    result = run(
        (
            point(START, 100),
            point(deposit.visible_at, 200, flows),
            point(START + 20 * DAY, 180, flows),
        ),
        deposit,
    )
    year = run((point(START, 100), point(START + 365 * DAY, 110)))
    return SimpleNamespace(
        change=str(result.change),
        twr=f"{result.twr:.2f}",
        drawdown=f"{result.drawdown:.2f}",
        xirr_365=f"{year.xirr:.2f}",
        after_tax=year.income.after_tax,
        goal_pct=year.income.goal_pct,
    )


def test_deposit_not_profit(deposit_not_profit_case):
    r = deposit_not_profit_case
    assert (r.change, r.twr, r.drawdown) == ("-20", "-0.10", "-0.10")
    assert r.xirr_365 == "0.10" and r.after_tax is None and r.goal_pct is None


def test_flat_deposit_and_sampled_drawdown():
    deposit = event(START + 10 * DAY, "deposit", "100")
    flows = (flow(deposit),)
    points = (
        point(START, 100),
        point(deposit.visible_at, 200, flows),
        point(START + 15 * DAY, 200, flows),
    )
    flat = run(points, deposit)
    assert flat.twr == flat.change == flat.drawdown == 0 and flat.xirr is None
    draw = run(
        (
            *points,
            point(START + 20 * DAY, 150, flows),
            point(START + 25 * DAY, 250, flows),
        ),
        deposit,
    )
    assert draw.max_drawdown == D("-.25") and draw.drawdown == 0
    assert draw.sampling == "statement_and_boundary"
    assert flat.income.pre_tax is None and "interval_incomplete" in flat.income.reasons


def test_missing_boundary_never_interpolated_or_counted_twice():
    d = event(START + 10 * DAY, "deposit", "100")
    f = flow(d)
    start, end = point(START, 100), point(END, 210, (f,))
    r = run((start, end), d)
    assert r.change == 10 and r.twr is r.drawdown is None and r.xirr is not None
    for flows in ((), (f, f), (f.model_copy(update={"aud": D(99)}),)):
        bad = run((start, point(d.visible_at, 200, (f,)), point(END, 210, flows)), d)
        assert bad.twr is bad.change is bad.xirr is None
    missing = run((start, point(d.visible_at, 200), end), d)
    assert missing.twr is None


def test_internal_transfer_neutral():
    from desk.transfers import links

    other = uuid4()
    at = START + 10 * DAY
    out = event(at, "transfer", "-50", reference="move", counterparty_ref=str(other))
    inc = event(
        at,
        "transfer",
        "50",
        account=other,
        reference="move",
        counterparty_ref=str(ACCOUNT),
    )
    points = tuple(point(t, 100, scope=(ACCOUNT, other)) for t in (START, END))
    r = run(points, out, inc, transfer_links=tuple(links([out, inc], points[-1].cut)))
    assert r.change == r.twr == 0


def test_xirr_signs_netted_by_date_and_unbracketed():
    out = event(START + 30 * DAY, "withdrawal", "-60")
    inc = event(START + 60 * DAY, "deposit", "60")
    f, g = flow(out), flow(inc)
    r = run(
        (
            point(START, 100),
            point(out.visible_at, 40, (f,)),
            point(inc.visible_at, 100, (f, g)),
            point(END, 110, (f, g)),
        ),
        out,
        inc,
    )
    assert r.xirr is None and r.twr == D(".1")
    inc = event(out.visible_at, "deposit", "60")
    flows = (f, flow(inc))
    net = run(
        (
            point(START, 100),
            point(out.visible_at, 100, flows),
            point(START + 365 * DAY, 110, flows),
        ),
        out,
        inc,
    )
    assert abs(net.xirr - D(".1")) < D("1e-10")
    assert run((point(START, 1), point(END, 1000))).xirr is None
    assert run((point(START, 0), point(END, 10))).twr is None


def terms(**changes):
    return BenchmarkTerms(
        **(
            {
                "instrument_id": PASSIVE,
                "scope": (ACCOUNT,),
                "mandate_revision": 1,
                "elected_at": START - DAY,
                "election_digest": "b" * 64,
                "election_locator": "page:1/item:1",
                "starts_at": START,
                "ends_at": END,
                "lot_size": "1",
                "cost_rate": "0",
                "fx_cost_rate": "0",
                "distributions": (),
                "distribution_digest": "c" * 64,
                "distribution_locator": "page:1/item:2",
            }
            | changes
        )
    )


def policy(*rules):
    return ScoreMandate(**MANDATE.model_dump(), terms=rules)


def test_benchmark_same_flows_and_explicit_distribution_and_lots():
    at = START + 10 * DAY
    deposit = event(at, "deposit", "100")
    fs = (flow(deposit),)
    points = (
        point(START, 100, benchmark=10),
        point(at, 200, fs, benchmark=20),
        point(END, 220, fs, benchmark=30),
    )
    r = run(points, deposit, mandate=policy(terms()))
    assert r.benchmark.closing_aud == 450 and r.benchmark.twr == 2
    assert r.relative_twr == D("-1.9")
    paid = terms(distributions=(Distribution(at=at, aud_per_unit="1"),))
    assert run(points, deposit, mandate=policy(paid)).benchmark.closing_aud == 460
    assert run(
        points, deposit, mandate=policy(terms(cost_rate="0.01"))
    ).benchmark.closing_aud == D("428.10")
    for mandate in (
        MANDATE,
        policy(terms(elected_at=START)),
        policy(terms(instrument_id=uuid4())),
    ):
        absent = run(points, deposit, mandate=mandate)
        assert absent.relative_twr is None and absent.twr == D(".10")
    missing = run(
        (points[0], point(at, 200, fs), points[-1]), deposit, mandate=policy(terms())
    )
    assert missing.relative_twr is None and missing.twr == D(".10")


def test_active_sleeve_purchases_include_fee_not_portfolio_flow():
    at = START + 10 * DAY
    buy = event(at, "buy", "-10", symbol=EQUITY.id, qty="1", price="10", fee="1")
    points = (
        point(START, 200, benchmark=10, active=(10, 10)),
        point(at, 199, benchmark=10, active=(11, 10)),
        point(END, 210, benchmark=10, active=(11, 11)),
    )
    r = run(points, buy, mandate=policy(terms()))
    assert r.change == 10 and r.active.change == 10
    assert r.active.twr == D(".089") and r.active.benchmark.closing_aud == 111
    assert r.active.relative_twr == D(".089")


def test_realised_gain_not_proceeds_and_cost_once():
    buy = event(
        START + 5 * DAY,
        "buy",
        "-30",
        qty="2",
        symbol=EQUITY.id,
        fee="2",
        price="15",
        ref="lot",
    )
    sale = event(
        START + 8 * DAY,
        "sell",
        "40",
        qty="-2",
        symbol=EQUITY.id,
        fee="1",
        price="20",
        parcel_ref="lot",
    )
    fee = event(START + 10 * DAY, "fee", "-3")
    points = (point(START, 100), point(END, 104))
    income = run(points, buy, sale, fee).income
    assert income.realised == 7 and income.costs == 3 and income.pre_tax == 4
    unknown = event(START, "opening_units", None, qty="2", symbol=EQUITY.id, ref="lot")
    assert run(points, unknown, sale, fee).income.pre_tax is None


def test_unknown_classification_and_return_of_capital():
    dist = event(
        START + 3 * DAY,
        "distribution",
        "10",
        symbol=EQUITY.id,
        ref="fund",
        withheld="2",
    )
    points = (point(START, 100), point(END, 108))
    assert run(points, dist).income.pre_tax is None

    def component(name):
        return event(
            END,
            "classification",
            "3",
            symbol=EQUITY.id,
            component=name,
            authority="fixture",
            allocation_ref="fund",
            period={"start": START.date(), "end": END.date()},
        )

    result = run(points, dist, component("return_of_capital")).income
    assert result.pre_tax == 7 and result.returned_capital == 3 and result.liquid == 8
    assert run(points, dist, component("unsupported")).income.pre_tax is None


def test_leap_clamp_and_ambiguous_window():
    at = datetime(2024, 2, 29, 12, tzinfo=UTC)
    start = datetime(2023, 2, 28, 12, tzinfo=UTC)
    points = (point(start, 100), point(at, 100))
    assert run(points).income.starts_at == start
    e = event(datetime(2023, 3, 1, tzinfo=UTC), "fee", "-1")
    assert run(points, e).income.pre_tax is None


@pytest.fixture
def equity_multiplier():
    return D(1)


@pytest.fixture
def ledger(db, tmp_path, monkeypatch, equity_multiplier):
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(tmp_path / "evidence"))
    period = Interval(start=date(2023, 12, 1), end=date(2025, 1, 2))
    owner = uuid4()
    account = Account(
        id=ACCOUNT,
        provider="synthetic",
        entity="test",
        product="fixture",
        private_key=uuid4(),
        masked_label="A",
        mode="real",
        kind="native",
        coverage=period,
        exclusion_reason=None,
        ownership=Ownership(
            status="verified_sole", effective=period, evidence_id=uuid4(), share="1"
        ),
    )
    passive = EQUITY.model_copy(update={"id": PASSIVE})
    foreign = EQUITY.model_copy(
        update={"quote_currency": "USD", "multiplier": equity_multiplier}
    )
    onboard(
        db,
        MandateDraft(
            owner_id=owner,
            expected_revision=0,
            effective=period,
            accounts=(account,),
            restrictions=(),
            instruments=(foreign, passive),
            mandate=MANDATE,
            aliases=(
                AliasAssignment(
                    id=uuid4(),
                    namespace="ticker",
                    venue="XASX",
                    value="SYN",
                    instrument_id=EQUITY.id,
                    effective=period,
                ),
            ),
        ),
    )

    def rev():
        return db.execute("SELECT revision FROM owner").fetchone()[0]

    def cut(at=END, scope=(ACCOUNT,)):
        return Cut(as_of=at, scope=scope, known_revision=rev())

    def update(start, end, mandate=MANDATE, accounts=(account,)):
        return onboard(
            db,
            MandateDraft(
                owner_id=owner,
                expected_revision=rev(),
                effective=Interval(start=start.date(), end=end.date()),
                accounts=accounts,
                restrictions=(),
                mandate=mandate,
            ),
        )

    def admit(*rows, account=ACCOUNT, zone="UTC", basis="trade_date"):
        ref = str(uuid4())
        original = tmp_path / "statement"
        original.write_text(ref + json.dumps(rows))
        scope = ImportScope(
            owner_id=owner,
            account_id=account,
            source_ref=ref,
            period=period,
            basis=basis,
            zone=zone,
            issued=END.date(),
            observed=END,
            rights="synthetic",
            retain_until=None,
            parser_version="canonical/1",
            mapping_version="reviewed/1",
            original=original,
        )
        path = tmp_path / "rows.csv"
        with path.open("w", newline="") as file:
            writer = csv.DictWriter(file, HEADER.split(","))
            writer.writeheader()
            for n, row in enumerate(rows, 1):
                writer.writerow(
                    {
                        "account_ref": str(account),
                        "source_ref": ref,
                        "external_id": str(uuid4()),
                        "locator": f"page:1/item:{n}",
                        "group_ref": f"g{n}",
                    }
                    | row
                )
        p = preview(db, path, scope)
        batch = approve(db, p.id, p.revision)
        assert not batch.quarantines
        post(db, batch, batch.revision)
        return db.execute(
            "SELECT id FROM document WHERE source_ref=%s", (ref,)
        ).fetchone()[0]

    def review(
        doc,
        streams=("capital", "income", "costs"),
        start=START,
        *,
        account=ACCOUNT,
        end=END,
    ):
        for stream in streams:
            record_review(
                db,
                owner,
                rev(),
                account_id=account,
                document_id=doc,
                locator="page:1/item:1",
                stream=stream,
                starts_at=start,
                ends_at=end,
                complete=True,
            )

    with db.transaction():
        digest = evidence.store(db, b"synthetic mark evidence", None)

    def marks(*items):
        return record_marks(
            db,
            owner,
            rev(),
            tuple(m.model_copy(update={"digest": digest}) for m in items),
        )

    return SimpleNamespace(
        owner=owner,
        account=account,
        update=update,
        cut=cut,
        admit=admit,
        review=review,
        marks=marks,
        digest=digest,
        rev=rev,
    )


def row(
    kind, at, gross=None, *, units=None, currency="AUD", ref=None, fee=None, **details
):
    return {
        "kind": kind,
        "external_id": ref or str(uuid4()),
        "effective_date": (at - DAY).date().isoformat(),
        "instrument_ref": "XASX:SYN" if units or kind == "dividend" else None,
        "quantity": units,
        "currency": currency if gross else None,
        "gross": gross,
        "fee": fee,
        "details_json": json.dumps(details),
    }


def control(at, gross, units=None):
    return row(
        "control",
        at,
        gross,
        units=units,
        basis="trade_date",
        dimension="units" if units else "cash",
        cut=at.isoformat(),
        precision=2,
    )


def test_quiet_interval_pinned_review_and_replay(db, ledger):
    x = ledger
    x.admit(row("opening_cash", START, "100"))
    doc = x.admit(control(START, "100"), control(END, "100"))
    incomplete = report(db, x.cut())
    assert incomplete.scorecard.twr is incomplete.scorecard.income.pre_tax is None
    x.review(doc)
    old = x.cut()
    quiet = report(db, old)
    assert quiet.scorecard.twr == quiet.scorecard.income.pre_tax == 0
    assert quiet.prior is None and quiet.digest == report(db, old).digest
    before = report(db, x.cut(START))
    pin_review(db, x.owner, x.rev(), before.digest)
    current = report(db, x.cut())
    assert current.prior.digest == before.digest and current.prior.nav_delta == 0
    assert report(db, old) == quiet
    assert current.known_at.tzinfo and current.digest != quiet.digest
    assert db.execute("SELECT count(*) FROM report_snapshot").fetchone() == (4,)


def test_backdated_activity_invalidates_review_even_when_balances_match(db, ledger):
    x = ledger
    x.admit(row("opening_cash", START, "100"))
    doc = x.admit(control(START, "100"), control(END, "100"))
    x.review(doc)
    old = x.cut()
    assert report(db, old).scorecard.income.pre_tax == 0
    x.admit(
        row("fee", START + 10 * DAY, "-2"),
        row("interest", START + 12 * DAY, "2", withheld="0", payment="2024-01-12"),
    )
    result = report(db, x.cut())
    assert result.valuation.nav_aud == 100 and result.scorecard.income.pre_tax is None
    assert report(db, old).scorecard.income.pre_tax == 0


def test_deposit_and_benchmark_evidence_in_report(db, ledger):
    x = ledger
    at = START + 5 * DAY
    x.admit(row("opening_cash", START, "100"), row("deposit", at, "100"))
    doc = x.admit(control(START, "100"), control(at, "200"), control(END, "200"))
    x.review(doc)
    x.marks(price(START, PASSIVE, 10), price(at, PASSIVE, 10), price(END, PASSIVE, 11))
    record_terms(
        db,
        x.owner,
        x.rev(),
        terms(election_digest=x.digest, distribution_digest=x.digest),
    )
    result = report(db, x.cut())
    assert result.scorecard.change == result.scorecard.twr == 0
    assert result.scorecard.relative_twr == D("-.1")
    db.execute("UPDATE blob SET unavailable_at=now() WHERE digest=%s", (x.digest,))
    stale = report(db, x.cut())
    assert stale.scorecard.relative_twr is None and stale.scorecard.twr == 0
    assert stale.digest != result.digest


def test_foreign_direct_drp_and_missing_dated_fx(db, ledger):
    x = ledger
    at = START + 6 * DAY
    x.admit(
        row("opening_cash", START, "100"),
        row("dividend", at, "10", ref="dist", currency="USD", withheld="2"),
        row(
            "drp",
            at,
            "-8",
            units="1",
            currency="USD",
            distribution_ref="dist",
            fee="0",
            direct=True,
        ),
    )
    doc = x.admit(control(START, "100"), control(END, "100"), control(END, None, "1"))
    x.review(doc)
    x.marks(
        price(END, EQUITY.id, 15).model_copy(update={"currency": "USD"}),
        FX(**citation(END), currency="USD", aud_per_unit="3"),
    )
    assert report(db, x.cut()).scorecard.income.pre_tax is None
    x.marks(FX(**citation(at), currency="USD", aud_per_unit="2"))
    result = report(db, x.cut()).scorecard.income
    assert (result.gross, result.withheld, result.reinvested, result.liquid) == (
        20,
        4,
        16,
        0,
    )
    assert result.pre_tax == 20 and result.after_tax is None


def test_mixed_day_or_next_midnight_does_not_establish_pre_flow_nav():
    d = event(START + 5 * DAY, "deposit", "100")
    f = flow(d)
    points = (point(START, 100), point(d.visible_at, 199, (f,)), point(END, 199, (f,)))
    fee = event(d.visible_at, "fee", "-1")
    result = run(points, d, fee)
    assert result.change == -1 and result.twr is result.drawdown is None
    # A next-day trade stamped exactly at midnight is not part of yesterday.
    buy = event(
        d.visible_at + DAY,
        "buy",
        "-10",
        qty="1",
        symbol=EQUITY.id,
        price="10",
        fee="1",
        executed_at=d.visible_at,
    )
    assert run(points, d, buy).twr is None
    later = event(d.visible_at + DAY, "fee", "-1")
    assert run(points, d, later).twr is not None
    without_statement = points[1].model_copy(
        update={
            "reconciliation": points[1].reconciliation.model_copy(update={"checks": ()})
        }
    )
    assert run((points[0], without_statement, points[2]), d).twr is None


def test_active_payout_and_disposal_are_outflows_once():
    opening = event(
        START,
        "opening_units",
        None,
        qty="10",
        symbol=EQUITY.id,
        ref="lot",
        basis_aud="100",
    )
    pay = event(START + 8 * DAY, "dividend", "10", symbol=EQUITY.id, withheld="2")
    sale = event(
        START + 12 * DAY,
        "sell",
        "50",
        qty="-5",
        symbol=EQUITY.id,
        price="10",
        fee="1",
        parcel_ref="lot",
    )
    points = (
        point(START, 100, active=(10, 10)),
        point(pay.visible_at, 108, active=(10, 10)),
        point(sale.visible_at, 107, active=(5, 10)),
        point(END, 107, active=(5, 10)),
    )
    result = run(points, opening, pay, sale)
    assert result.active.change == result.change == 7
    assert result.active.twr == D("0.0692")
    assert result.income.pre_tax == 9


def test_independent_passive_payment_quote_with_no_portfolio_statement(db, ledger):
    x = ledger
    x.admit(row("opening_cash", START, "100"))
    doc = x.admit(control(START, "100"), control(END, "100"))
    x.review(doc)
    at = START + 45 * DAY
    x.marks(price(START, PASSIVE, 10), price(END, PASSIVE, 20))
    record_terms(
        db,
        x.owner,
        x.rev(),
        terms(
            election_digest=x.digest,
            distribution_digest=x.digest,
            distributions=(Distribution(at=at, aud_per_unit="1"),),
        ),
    )
    without = report(db, x.cut())
    assert without.scorecard.relative_twr is None and without.scorecard.twr == 0
    x.marks(price(at, PASSIVE, 10))
    result = report(db, x.cut())
    assert len(result.points) == 2 and result.scorecard.benchmark.closing_aud == 220
    assert result.scorecard.relative_twr == D("-1.2")


def test_reviews_do_not_override_a_gap_or_unavailable_original(db, ledger):
    x = ledger
    x.admit(row("opening_cash", START, "100"))
    doc = x.admit(control(START, "100"), control(END, "100"))
    x.review(doc, start=START + DAY)
    assert report(db, x.cut()).scorecard.twr is None
    x.review(doc, ("capital",))
    partial = report(db, x.cut())
    assert partial.scorecard.twr == 0 and partial.scorecard.income.pre_tax is None
    with pytest.raises(ValueError, match="outside statement"):
        x.review(doc, start=START - 40 * DAY)
    x.review(doc)
    assert report(db, x.cut()).scorecard.income.pre_tax == 0
    db.execute(
        "UPDATE blob SET unavailable_at=now() WHERE digest=(SELECT original_digest FROM document WHERE id=%s)",
        (doc,),
    )
    lost = report(db, x.cut())
    assert lost.scorecard.income.pre_tax is lost.scorecard.twr is None


def test_correction_invalidates_review_without_rewriting_prior_report(db, ledger):
    from desk.journal import replay, void

    x = ledger
    x.admit(
        row("opening_cash", START, "100"),
        row("interest", START + 6 * DAY, "2", withheld="0", payment="2024-01-06"),
        row("fee", START + 8 * DAY, "-2"),
    )
    doc = x.admit(control(START, "100"), control(END, "100"))
    x.review(doc)
    old = x.cut()
    first = report(db, old)
    assert first.scorecard.income.pre_tax == 0 and first.scorecard.income.costs == 2
    for event in replay(db, old).events:
        if event.data.kind in ("fee", "interest"):
            void(db, event.id, "synthetic correction", x.rev())
    current = report(db, x.cut())
    assert current.valuation.nav_aud == 100 and current.scorecard.income.pre_tax is None
    assert report(db, old) == first


def test_no_report_performance_across_intervening_scope_exclusion(db, ledger):
    from desk.scope import scope_at

    x = ledger
    x.admit(row("opening_cash", START, "100"))
    doc = x.admit(control(START, "100"), control(END, "100"))
    x.review(doc)
    snapshot = scope_at(db, x.owner, START.date(), x.rev())
    temporary = Interval(start=date(2024, 6, 1), end=date(2024, 6, 5))
    account = snapshot.accounts[0].model_copy(
        update={"exclusion_reason": "synthetic exclusion"}
    )
    onboard(
        db,
        MandateDraft(
            owner_id=x.owner,
            expected_revision=x.rev(),
            effective=temporary,
            accounts=(account,),
            restrictions=(),
            instruments=(),
            mandate=MANDATE,
        ),
    )
    current = report(db, x.cut())
    assert current.scorecard.twr is current.scorecard.income.pre_tax is None


def test_xirr_negative_and_less_than_365_elapsed_days():
    short = run((point(START + timedelta(hours=1), 100), point(START + 365 * DAY, 90)))
    assert short.xirr is None and short.twr == D("-.1")
    loss = run((point(START, 100), point(START + 365 * DAY, 90)))
    assert abs(loss.xirr + D(".1")) < D("1e-10")


def test_reviewed_election_cannot_be_repriced_after_observing_result(db, ledger):
    x = ledger
    elected = terms(election_digest=x.digest, distribution_digest=x.digest)
    first = record_terms(db, x.owner, x.rev(), elected)
    with pytest.raises(ValueError, match="frozen"):
        record_terms(
            db, x.owner, x.rev(), elected.model_copy(update={"cost_rate": D(".1")})
        )
    assert x.rev() == first
    with pytest.raises(ValueError, match="election"):
        record_terms(
            db, x.owner, x.rev(), elected.model_copy(update={"elected_at": START})
        )


def test_active_same_day_mixed_sequence_and_missing_statement():
    buy = event(
        START + 8 * DAY, "buy", "-10", qty="1", price="10", fee="0", symbol=EQUITY.id
    )
    pay = event(buy.visible_at, "dividend", "1", withheld="0", symbol=EQUITY.id)
    points = (
        point(START, 120, active=(10, 10)),
        point(pay.visible_at, 121, active=(11, 10)),
        point(END, 121, active=(11, 10)),
    )
    result = run(points, buy, pay)
    assert result.active.twr is None and result.twr is not None
    sample = points[1].model_copy(
        update={
            "reconciliation": points[1].reconciliation.model_copy(update={"checks": ()})
        }
    )
    assert run((points[0], sample, points[-1]), buy).active.twr is None


def test_incomplete_window_does_not_report_zero_observed_realisations():
    buy = event(
        START - 5 * DAY,
        "buy",
        "-10",
        qty="1",
        symbol=EQUITY.id,
        fee="0",
        price="10",
        ref="lot",
    )
    sale = event(
        START - 2 * DAY,
        "sell",
        "15",
        qty="-1",
        symbol=EQUITY.id,
        fee="0",
        price="15",
        parcel_ref="lot",
    )
    income = run((point(START + DAY, 105), point(END, 105)), buy, sale).income
    assert income.pre_tax is income.realised is None


def test_deposit_without_exact_statement_keeps_proven_period_change(db, ledger):
    x = ledger
    x.admit(row("opening_cash", START, "100"), row("deposit", START + 5 * DAY, "50"))
    doc = x.admit(control(START, "100"), control(END, "150"))
    x.review(doc)
    result = report(db, x.cut()).scorecard
    assert result.change == result.xirr == 0 and result.twr is result.drawdown is None
    assert "boundary_missing" in result.reasons


def test_next_day_opening_control_is_not_a_date_only_flow_close():
    e = event(START + 3 * DAY, "deposit", "100")
    fs = (flow(e),)
    sample = point(e.visible_at, 200, fs)
    check = sample.reconciliation.checks[0].model_copy(
        update={"statement_date": e.visible_at.date(), "zone": "UTC"}
    )
    sample = sample.model_copy(
        update={
            "reconciliation": sample.reconciliation.model_copy(
                update={"checks": (check,)}
            )
        }
    )
    result = run((point(START, 100), sample, point(END, 200, fs)), e)
    assert result.change == 0 and result.twr is None


def test_foreign_flow_requires_the_dated_fx_not_a_closing_conversion(db, ledger):
    x = ledger
    at = START + 4 * DAY
    x.admit(
        row("opening_cash", START, "100", currency="USD"),
        row("deposit", at, "100", currency="USD"),
    )
    doc = x.admit(
        *(
            control(t, gross) | {"currency": "USD"}
            for t, gross in ((START, "100"), (at, "200"), (END, "200"))
        )
    )
    x.review(doc)
    x.marks(
        FX(**citation(START), currency="USD", aud_per_unit="1"),
        FX(**citation(END), currency="USD", aud_per_unit="3"),
    )
    assert report(db, x.cut()).scorecard.change is None
    x.marks(FX(**citation(at), currency="USD", aud_per_unit="2"))
    result = report(db, x.cut()).scorecard
    assert result.change == 300 and result.twr == 2


def test_supersession_is_not_part_of_the_historical_digest(db, ledger):
    x = ledger
    x.admit(row("opening_cash", START, "100"))
    doc = x.admit(control(START, "100"), control(END, "100"))
    old = x.cut()
    before = report(db, old)
    x.review(doc)
    assert db.execute(
        "SELECT superseded FROM report_status WHERE digest=%s", (before.digest,)
    ).fetchone() == (True,)
    assert report(db, old) == before
    with pytest.raises(ValueError, match="stale report"):
        pin_review(db, x.owner, x.rev(), before.digest)


@pytest.mark.parametrize(
    "mid_statement,days_later", [(True, 10), (False, 1), (True, 1)]
)
def test_adjacent_reviews_survive_later_nonoverlapping_activity(
    db, ledger, mid_statement, days_later
):
    x = ledger
    mid = START + 60 * DAY
    x.admit(row("opening_cash", START, "100"))
    first = [control(START, "100")]
    if mid_statement:
        first.append(control(mid, "100"))
    doc = x.admit(*first)
    x.review(doc, end=mid)
    # row() takes the exclusive day end: +1 posts on mid's local date.
    x.admit(row("fee", mid + days_later * DAY, "-1"))
    second = x.admit(control(END, "99"))
    incomplete = report(db, x.cut())
    assert len(incomplete.mandate.reviews) == 3
    assert incomplete.scorecard.change is incomplete.scorecard.income.pre_tax is None
    x.review(second, start=mid)
    current = report(db, x.cut())
    assert len(current.mandate.reviews) == 6
    result = current.scorecard
    if mid_statement and days_later == 1:
        # T4/T7 still treat an exact midnight sample as ambiguous.
        check = current.points[1].reconciliation
        assert (
            check.excluded == (ACCOUNT,)
            and "cut_ambiguous" in check.statuses[0].reasons
        )
        assert result.change is result.twr is result.income.pre_tax is None
    else:
        assert result.income.pre_tax == result.change == -1


@pytest.mark.parametrize("minutes_later,retained", [(0, False), (1, True)])
def test_review_uses_exact_fill_instant(db, ledger, minutes_later, retained):
    x = ledger
    mid = START + 60 * DAY + timedelta(hours=12)
    x.admit(row("opening_cash", START, "100"))
    x.review(x.admit(control(START, "100")), end=mid)
    fill = mid + timedelta(minutes=minutes_later)
    x.admit(
        row(
            "buy",
            mid + DAY,
            "-10",
            units="1",
            currency="USD",
            fee="0",
            price="10",
            executed_at=fill.isoformat(),
        )
    )
    assert len(report(db, x.cut()).mandate.reviews) == (3 if retained else 0)


def test_income_validation_hides_input():
    income = run((point(START, 100), point(END, 100))).income
    with pytest.raises(ValidationError) as exc:
        Income.model_validate(income.model_dump() | {"pre_tax": "123.456"})
    assert "pre_tax" in str(exc.value) and "123.456" not in str(exc.value)


@pytest.mark.parametrize("zone", ["Australia/Sydney", "America/New_York"])
@pytest.mark.parametrize("buy", [True, False])
def test_active_xirr_nets_timed_fills_on_utc_boundary_date(zone, buy):
    au = zone == "Australia/Sydney"
    start = START - timedelta(minutes=30) if au else START
    end = start + 365 * DAY
    at = end - timedelta(minutes=15) if au else start + timedelta(hours=2)
    opening = event(
        START - DAY,
        "opening_units",
        None,
        qty="10",
        symbol=EQUITY.id,
        ref="lot",
        basis_aud="100",
    )
    # Same UTC date as the endpoint, but local execution is outside the UTC date range.
    price = 11 if au else 10
    qty = 1 if buy else -1
    fill = event(
        at,
        "buy" if buy else "sell",
        str(-qty * price),
        symbol=EQUITY.id,
        qty=str(qty),
        price=str(price),
        fee="0",
        parcel_ref=None if buy else "lot",
        zone=zone,
        executed_at=at.astimezone(ZoneInfo(zone)),
    )
    assert not start.date() <= fill.data.effective_date <= end.date()
    points = (
        point(start, 200, active=(10, 10)),
        point(end, 210 if au else 210 + qty, active=(10 + qty, 11)),
    )
    active = run(points, opening, fill).active
    assert active.xirr is not None and abs(active.xirr - D(".1")) < D("1e-10")


@pytest.fixture
def other_account(ledger):
    second = ledger.account.model_copy(
        update={"id": uuid4(), "private_key": uuid4(), "masked_label": "B"}
    )
    ledger.update(START - 2 * DAY, END + DAY, accounts=(ledger.account, second))
    return second.id


@pytest.mark.parametrize(
    "case",
    [
        "quiet",
        "deposit",
        "transfer",
        "next_day_receipt",
        "difference",
        "common",
        "new_currency",
        "partial",
    ],
)
def test_consolidated_staggered_statement_cadence(db, ledger, other_account, case):
    x = ledger
    other = other_account
    mid = START + 31 * DAY
    x.admit(row("opening_cash", START, "100"))
    x.admit(row("opening_cash", START, "100"), account=other)
    a = b = "100"
    if case == "deposit":
        x.admit(row("deposit", mid, "50"))
        a = "150"
    elif case in ("transfer", "next_day_receipt"):
        x.admit(
            row("transfer", mid, "-20", reference="pair", counterparty_ref=str(other))
        )
        x.admit(
            row(
                "transfer",
                mid + DAY if case == "next_day_receipt" else mid,
                "20",
                reference="pair",
                counterparty_ref=str(ACCOUNT),
            ),
            account=other,
        )
        a, b = "80", "120"
    x.review(
        x.admit(
            control(START, "100"),
            control(mid, "99" if case == "difference" else a),
            control(END, a),
        )
    )
    annual = [control(START, "100"), control(END, b)]
    if case == "common":
        annual.insert(1, control(mid, b))
    elif case in ("new_currency", "partial"):
        x.admit(
            row(
                "fx",
                START + 10 * DAY,
                "-20",
                fee="0",
                received_currency="USD",
                received="10",
                rate="2",
                fee_included=True,
            ),
            account=other,
        )
        annual = [
            control(START, "100"),
            control(END, "80"),
            control(END, "10") | {"currency": "USD"},
        ]
        if case == "partial":
            annual.append(control(mid, "10") | {"currency": "USD"})
        x.marks(FX(**citation(END), currency="USD", aud_per_unit="2"))
    x.review(x.admit(*annual, account=other), account=other)
    current = report(db, x.cut(scope=(ACCOUNT, other)))
    r = current.scorecard
    if case in ("difference", "partial"):
        expected = "difference" if case == "difference" else "bridge_missing"
        assert expected in {c.reason for c in current.points[1].reconciliation.checks}
        assert r.change is r.xirr is r.income.pre_tax is None
        return
    assert r.change == r.xirr == r.income.pre_tax == 0
    assert len(current.points) == (3 if case == "common" else 2)
    if case == "deposit":
        assert r.twr is r.drawdown is None and "boundary_missing" in r.reasons
    else:
        assert r.twr == r.drawdown == 0


@pytest.mark.parametrize("change", ["rollover", "portfolio", "active", "gap", "swap"])
def test_report_preserves_only_continuous_benchmark_roles(db, ledger, change):
    x = ledger
    opening = MANDATE.model_copy(update={"active_benchmark_id": EQUITY.id})
    election = x.update(START - DAY, END + DAY, opening)
    x.admit(row("opening_units", START, units="10", basis_aud="100"))
    x.review(x.admit(control(START, None, "10"), control(END, None, "10")))
    for t in (START, END):
        x.marks(
            price(t, PASSIVE, 10),
            price(t, EQUITY.id, 10).model_copy(update={"currency": "USD"}),
            FX(**citation(t), currency="USD", aud_per_unit="1"),
            Sleeve(
                **citation(t),
                account_id=ACCOUNT,
                instrument_id=EQUITY.id,
                sleeve="active",
            ),
        )
    for key in (PASSIVE, EQUITY.id):
        record_terms(
            db,
            x.owner,
            x.rev(),
            terms(
                instrument_id=key,
                mandate_revision=election,
                election_digest=x.digest,
                distribution_digest=x.digest,
            ),
        )
    old = x.cut()
    changes = {
        "rollover": {"review_minutes": 30},
        "portfolio": {"portfolio_benchmark_id": EQUITY.id},
        "active": {"active_benchmark_id": PASSIVE},
        "gap": {"active_benchmark_id": None},
        "swap": {"portfolio_benchmark_id": EQUITY.id, "active_benchmark_id": PASSIVE},
    }
    # Changes between samples expire before close; a swap at close retains the same ID set.
    start = END if change in ("rollover", "swap") else START + 60 * DAY
    x.update(start, start + DAY, opening.model_copy(update=changes[change]))
    before = report(db, old).scorecard
    assert before.relative_twr == before.active.relative_twr == 0
    current = report(db, x.cut())
    assert {t.mandate_revision for t in current.mandate.terms} == {election}
    r = current.scorecard
    for metric, broken in (
        (r, change in ("portfolio", "swap")),
        (r.active, change in ("active", "gap", "swap")),
    ):
        assert metric.twr == metric.change == 0
        if broken:
            assert metric.relative_twr is metric.benchmark is None
            assert metric.benchmark_reason == "benchmark_mandate_discontinuous"
        else:
            assert metric.relative_twr == 0 and metric.benchmark_reason is None


def usd_price(at, amount, **changes):
    return price(at, EQUITY.id, amount).model_copy(
        update={"currency": "USD", **changes}
    )


@pytest.mark.parametrize("seller_monthly", [True, False])
def test_staggered_sale_without_parcel_selection(
    db, ledger, other_account, seller_monthly
):
    x = ledger
    mid = START + 31 * DAY
    sale = START + 10 * DAY
    seller, quiet = (
        (ACCOUNT, other_account) if seller_monthly else (other_account, ACCOUNT)
    )
    x.admit(row("opening_cash", START, "100"), account=quiet)
    x.admit(
        row("opening_cash", START, "100", currency="USD"),
        row("opening_units", START, units="2", basis_aud="20"),
        row(
            "sell",
            sale,
            "10",
            units="-1",
            currency="USD",
            price="10",
            fee="0",
            ref="sale",
        ),
        row("settlement", sale + DAY, "10", currency="USD", execution_ref="sale"),
        account=seller,
    )
    quiet_controls = [control(START, "100"), control(END, "100")]
    if not seller_monthly:
        quiet_controls.append(control(mid, "100"))
    x.review(x.admit(*quiet_controls, account=quiet), account=quiet)
    controls = []
    for at in (START, mid, END) if seller_monthly else (START, END):
        controls.append(control(at, None, "2" if at == START else "1"))
        controls.append(
            control(at, "100" if at == START else "110") | {"currency": "USD"}
        )
        x.marks(usd_price(at, 10), FX(**citation(at), currency="USD", aud_per_unit="1"))
    x.review(x.admit(*controls, account=seller), account=seller)
    current = report(db, x.cut(scope=(ACCOUNT, other_account)))
    assert any(
        "selection_missing" in s.reasons
        for s in current.valuation.reconciliation.statuses
    )
    r = current.scorecard
    assert r.change == r.twr == r.xirr == r.drawdown == 0
    assert r.income.pre_tax is None and r.income.reasons == ("basis_unknown",)
    assert len(current.points) == 2


def test_active_drp_reinvests_dividend_already_paid_at_opening(db, ledger):
    x = ledger
    x.admit(
        row("opening_units", START - DAY, units="10"),
        row("dividend", START, "10", ref="dist", currency="USD", withheld="0"),
        row(
            "drp",
            START + 2 * DAY,
            "-10",
            units="1",
            currency="USD",
            distribution_ref="dist",
            fee="0",
            direct=False,
        ),
    )
    x.review(
        x.admit(
            control(START, None, "10"),
            control(START, "10") | {"currency": "USD"},
            control(END, None, "11"),
            control(END, "0") | {"currency": "USD"},
        )
    )
    for at in (START, END):
        x.marks(
            usd_price(at, 10),
            FX(**citation(at), currency="USD", aud_per_unit="1"),
            Sleeve(
                **citation(at),
                account_id=ACCOUNT,
                instrument_id=EQUITY.id,
                sleeve="active",
            ),
        )
    r = report(db, x.cut()).scorecard
    assert r.change == r.twr == 0
    assert r.income.reasons == ("drp_dates_differ",)
    assert r.active.reasons == ("drp_dates_differ",)
    assert r.active.change is r.active.twr is r.active.xirr is None


def test_consecutive_in_kind_outflows_use_latest_price_on_exit(
    db, ledger, other_account
):
    x = ledger
    first = END - 2 * DAY
    x.admit(
        row("opening_cash", START, "100"),
        row("opening_units", START, units="2", ref="lot"),
    )
    for at, ref in ((first, "one"), (END, "two")):
        x.admit(
            row(
                "transfer",
                at,
                units="-1",
                reference=ref,
                counterparty_ref=str(other_account),
                parcel_ref="lot",
            )
        )
        x.admit(
            row(
                "transfer", at, units="1", reference=ref, counterparty_ref=str(ACCOUNT)
            ),
            account=other_account,
        )
    controls = []
    for at, units in ((START, "2"), (first, "1"), (END, "0")):
        controls.extend((control(at, "100"), control(at, None, units)))
        x.marks(FX(**citation(at), currency="USD", aud_per_unit="1"))
    x.review(x.admit(*controls))
    x.marks(
        usd_price(START, 10), usd_price(first, 10, valid_until=END), usd_price(END, 21)
    )
    current = report(db, x.cut())
    assert not current.valuation.positions
    assert [f.aud for f in current.valuation.flows] == [-10, -21]
    r = current.scorecard
    assert r.change == 11 and r.twr == D(".1") and r.drawdown == 0
    # A first matching position cannot override contradictory evidence later.
    opening, middle, closing = current.points
    (pos,) = middle.positions
    wrong = pos.instrument.model_copy(update={"multiplier": D(2)})
    altered = middle.model_copy(
        update={"positions": (pos.model_copy(update={"instrument": wrong}),)}
    )
    conflict = score(
        (opening, altered, closing), replay(db, current.cut), current.mandate
    )
    assert conflict.twr is conflict.drawdown is None
    assert "boundary_missing" in conflict.reasons
    assert not current.mandate.boundary_instruments


@pytest.mark.parametrize(
    "monthly_zone,annual_zone",
    [("UTC", "UTC"), ("Australia/Sydney", "America/New_York")],
)
@pytest.mark.parametrize("on_monthly", [False, True])
def test_staggered_date_only_activity_at_monthly_close(
    db, ledger, other_account, monthly_zone, annual_zone, on_monthly
):
    x = ledger
    scope = (ACCOUNT, other_account)
    mid = datetime(2024, 2, 1, tzinfo=ZoneInfo(monthly_zone)).astimezone(UTC)
    affected = ACCOUNT if on_monthly else other_account
    for account, zone in zip(scope, (monthly_zone, annual_zone), strict=True):
        tz = ZoneInfo(zone)
        x.admit(row("opening_cash", START - DAY, "100"), account=account, zone=zone)
        if account == affected:
            # A date-only fee starting at midnight in UTC, or straddling
            # Sydney's month end in New York. No execution time is known.
            x.admit(
                row("fee", mid.astimezone(tz) + DAY, "-1"), account=account, zone=zone
            )
        controls = [
            control(at, amount)
            | {"effective_date": at.astimezone(tz).date().isoformat()}
            for at, amount in (
                (START, "100"),
                (END, "99" if account == affected else "100"),
            )
        ]
        if account == ACCOUNT:
            controls.append(control(mid.astimezone(tz), "100"))
        x.review(x.admit(*controls, account=account, zone=zone), account=account)
    partial = reconcile(db, x.cut(mid, scope))
    assert affected in partial.excluded
    assert any(
        g.reason == "cut_ambiguous"
        for s in partial.statuses
        if s.account_id == affected
        for g in s.journal_gaps
    )
    current = report(db, x.cut(scope=scope))
    r = current.scorecard
    if on_monthly:
        assert len(current.points) == 3
        assert r.change is r.twr is r.xirr is r.drawdown is r.income.pre_tax is None
    else:
        assert [p.cut.as_of for p in current.points] == [START, END]
        assert r.income.pre_tax == r.change == -1
        assert r.twr == r.drawdown == D("-.005")
        assert f"{r.xirr:.6f}" == "-0.004986"


@pytest.mark.parametrize("with_fee", [True, False])
def test_staggered_ambiguous_control_is_not_a_journal_timing_gap(
    db, ledger, other_account, with_fee
):
    x = ledger
    mid = START + 31 * DAY
    x.admit(row("opening_cash", START, "100"))
    x.review(x.admit(control(START, "100"), control(mid, "100"), control(END, "100")))
    x.admit(row("opening_cash", START, "100"), account=other_account)
    if with_fee:
        x.admit(row("fee", mid + DAY, "-1"), account=other_account)
    x.review(
        x.admit(
            control(START, "100"),
            control(END, "99" if with_fee else "100"),
            account=other_account,
        ),
        account=other_account,
    )
    # A control whose declared local date disagrees with its cut is not a
    # harmless date-only event. Availability does not itself create a sample.
    x.admit(
        row(
            "control",
            mid - 2 * DAY,
            "100",
            dimension="cash",
            precision=2,
            basis="available",
            cut=(mid - DAY).isoformat(),
        ),
        account=other_account,
        basis="available",
    )
    current = report(db, x.cut(scope=(ACCOUNT, other_account)))
    assert any(
        c.reason == "cut_ambiguous" for c in current.points[1].reconciliation.checks
    )
    assert current.scorecard.change is current.scorecard.income.pre_tax is None


@pytest.mark.parametrize("monthly", [True, False])
def test_staggered_pending_adjustment_blocks_income_not_returns(
    db, ledger, other_account, monthly
):
    x = ledger
    mid = START + 31 * DAY
    x.admit(row("opening_units", START, units="1", ref="lot", basis_aud="10"))
    x.admit(row("opening_cash", START, "100"), account=other_account)
    with pytest.raises(ValueError, match="negative basis"):
        x.admit(
            row(
                "basis_adjustment",
                START + 5 * DAY,
                "-11",
                authority="synthetic",
                period={"start": "2024-01-01", "end": "2024-02-01"},
                allocation_ref="lot",
            )
            | {"instrument_ref": "XASX:SYN"}
        )
    times = (START, mid, END) if monthly else (START, END)
    x.review(x.admit(*(control(t, None, "1") for t in times)))
    for t in times:
        x.marks(usd_price(t, 10), FX(**citation(t), currency="USD", aud_per_unit="1"))
    other_times = (START, END) if monthly else (START, mid, END)
    x.review(
        x.admit(*(control(t, "100") for t in other_times), account=other_account),
        account=other_account,
    )
    current = report(db, x.cut(scope=(ACCOUNT, other_account)))
    assert len(current.points) == 2
    r = current.scorecard
    assert r.change == r.twr == r.xirr == r.drawdown == 0
    assert r.income.pre_tax is None and r.income.reasons == ("pending_adjustment",)


@pytest.mark.parametrize("same_instant", [True, False])
def test_foreign_flow_rejects_superseded_fx_even_if_still_in_date(
    db, ledger, same_instant
):
    x = ledger
    x.admit(
        row("opening_cash", START, "100", currency="USD"),
        row("deposit", END, "50", currency="USD"),
    )
    x.review(
        x.admit(
            control(START, "100") | {"currency": "USD"},
            control(END, "150") | {"currency": "USD"},
        )
    )
    x.marks(FX(**citation(START), currency="USD", aud_per_unit="1"))
    x.marks(
        FX(
            **(citation(END if same_instant else END - DAY) | {"valid_until": END}),
            currency="USD",
            aud_per_unit="2",
        )
    )
    old = report(db, x.cut())
    assert old.scorecard.twr == 1 and old.valuation.flows[0].aud == 100
    x.marks(FX(**citation(END), currency="USD", aud_per_unit="3"))
    current = report(db, x.cut())
    assert current.scorecard.twr == 2 and current.valuation.flows[0].aud == 150
    # Cumulative observations may include both rates. Only the latest
    # eligible one can corroborate the signed conversion at the sample.
    both = (*old.valuation.observations, *current.valuation.observations)
    book = replay(db, current.cut)
    for flows in (current.valuation.flows, old.valuation.flows):
        end = current.valuation.model_copy(
            update={"observations": both, "flows": flows}
        )
        r = score((current.points[0], end), book, current.mandate)
        if flows == old.valuation.flows:
            assert r.twr is r.drawdown is None and "boundary_missing" in r.reasons
        else:
            assert r.twr == 2


@pytest.mark.parametrize("equity_multiplier", [D(5)])
def test_in_kind_exit_between_samples_requires_proven_multiplier_and_quote(
    db, ledger, other_account
):
    x = ledger
    trade = START + 10 * DAY
    x.admit(
        row("opening_cash", START, "100", currency="USD"),
        row(
            "buy",
            trade,
            "-50",
            units="1",
            currency="USD",
            price="10",
            fee="0",
            ref="lot",
        ),
        row("settlement", trade + DAY, "-50", currency="USD", execution_ref="lot"),
        row(
            "transfer",
            END,
            units="-1",
            reference="exit",
            counterparty_ref=str(other_account),
            parcel_ref="lot",
        ),
    )
    x.admit(
        row(
            "transfer", END, units="1", reference="exit", counterparty_ref=str(ACCOUNT)
        ),
        account=other_account,
    )
    x.review(
        x.admit(
            control(START, "100") | {"currency": "USD"},
            control(END, "50") | {"currency": "USD"},
            control(END, None, "0"),
        )
    )
    for at in (START, END):
        x.marks(FX(**citation(at), currency="USD", aud_per_unit="2"))
    missing = report(db, x.cut())
    assert missing.scorecard.change is missing.scorecard.twr is None
    assert not missing.mandate.boundary_instruments
    x.marks(usd_price(END, 12))
    current = report(db, x.cut())
    assert not any(p.positions for p in current.points)
    assert current.valuation.flows[0].aud == -120
    assert current.scorecard.change == 20
    assert current.scorecard.twr == D(".1") and current.scorecard.drawdown == 0
    assert report(db, current.cut).digest == current.digest
    assert report(db, missing.cut).digest == missing.digest
    policy = current.mandate
    (instrument,) = policy.boundary_instruments
    assert instrument.id == EQUITY.id and instrument.multiplier == 5
    book = replay(db, current.cut)
    for instruments in (
        (),
        (instrument.model_copy(update={"multiplier": D(1)}),),
        (instrument.model_copy(update={"quote_unit": "cents"}),),
        (instrument.model_copy(update={"quote_currency": "AUD"}),),
    ):
        bad = policy.model_copy(update={"boundary_instruments": instruments})
        r = score(current.points, book, bad)
        assert r.twr is r.drawdown is None and "boundary_missing" in r.reasons
    for expired_type in (FX, Price):
        # T8 corrections may shorten validity at the same effective instant.
        # A stale correction must not revive the original longer deadline.
        older = []
        corrected = []
        for o in current.valuation.observations:
            if not isinstance(o.mark, expired_type):
                corrected.append(o)
                continue
            mark = o.mark.model_copy(update={"effective_at": END - DAY})
            older.append(
                Observation(
                    mark=mark.model_copy(update={"id": uuid4()}),
                    revision=o.revision - 1,
                )
            )
            corrected.append(
                Observation(
                    mark=mark.model_copy(update={"valid_until": END - DAY}),
                    revision=o.revision,
                )
            )
        for observations in (tuple(corrected), (*older, *corrected)):
            end = current.valuation.model_copy(update={"observations": observations})
            r = score((current.points[0], end), book, policy)
            assert r.twr is r.drawdown is None and "boundary_missing" in r.reasons
