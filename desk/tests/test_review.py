import csv
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from desk import evidence
from desk.budget import Spend, budget, record_spend
from desk.db import Cut
from desk.imports import HEADER, ImportScope, approve, preview
from desk.jobs import run_one
from desk.journal import post
from desk.reports import record_review, report
from desk.review import Action, ReviewEntry, Statement, review, save_review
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
from desk.valuation import FX, Netting, Price, record_marks

DAY = timedelta(days=1)
NOW = datetime(2025, 6, 30, 12, tzinfo=UTC)
START = NOW - 10 * DAY
NEXT_DAY = NOW.date() + DAY
MONTH = date(2025, 6, 1)


@pytest.fixture
def owner(db, monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(tmp_path / "evidence"))
    owner_id, account, private_key = uuid4(), uuid4(), uuid4()
    period = Interval(start=date(2025, 1, 1), end=date(2027, 1, 1))
    settings = {
        "residency": "unknown",
        "income_definition": "unknown",
        "source_validity_days": 2,
        "review_minutes": 30,
        "monthly_target_aud": "10",
        "monthly_ceiling_aud": "15",
        "drawdown_review": "0.10",
        "alert_materiality_aud": "5",
    }

    def revision():
        return db.execute("SELECT revision FROM owner").fetchone()[0]

    def configure(
        expected=0,
        effective=period,
        coverage=period,
        ownership=period,
        fund=None,
        **changes,
    ):
        onboard(
            db,
            MandateDraft(
                owner_id=owner_id,
                expected_revision=expected,
                effective=effective,
                mandate=Mandate(**(settings | changes)),
                restrictions=(),
                instruments=(fund,) if fund else (),
                aliases=(
                    AliasAssignment(
                        id=uuid4(),
                        namespace="ticker",
                        venue="XASX",
                        value="SYN",
                        instrument_id=fund.id,
                        effective=period,
                    ),
                )
                if fund
                else (),
                accounts=(
                    Account(
                        id=account,
                        provider="synthetic",
                        entity="fixture",
                        product="test",
                        private_key=private_key,
                        masked_label="A",
                        mode="real",
                        kind="native",
                        coverage=coverage,
                        exclusion_reason=None,
                        ownership=Ownership(
                            status="verified_sole",
                            effective=ownership,
                            evidence_id=uuid4(),
                            share="1",
                        ),
                    ),
                ),
            ),
        )

    configure()

    def admit(*rows, basis="trade_date", currency="AUD", quantity=None):
        original = tmp_path / "original"
        ref = str(uuid4())
        original.write_text(ref + json.dumps((rows, quantity), default=str))
        file = tmp_path / "rows.csv"
        with file.open("w", newline="") as f:
            writer = csv.DictWriter(f, HEADER.split(","))
            writer.writeheader()
            for i, (kind, when, amount) in enumerate(rows, 1):
                details = {}
                if kind == "control":
                    details.update(
                        basis=basis,
                        dimension="units" if quantity else "cash",
                        cut=when.isoformat(),
                        precision=2,
                    )
                elif kind == "buy":
                    details["price"] = "10"
                writer.writerow(
                    {
                        "account_ref": str(account),
                        "source_ref": ref,
                        "external_id": str(uuid4()),
                        "locator": f"page:1/item:{i}",
                        "group_ref": f"g{i}",
                        "kind": kind,
                        "effective_date": (when if kind == "control" else when - DAY)
                        .date()
                        .isoformat(),
                        "instrument_ref": "XASX:SYN" if quantity else None,
                        "quantity": quantity,
                        "settlement_date": (when + DAY).date().isoformat()
                        if kind == "buy"
                        else None,
                        "fee": "0" if kind == "buy" else None,
                        "currency": currency if amount is not None else None,
                        "gross": amount,
                        "details_json": json.dumps(details),
                    }
                )
        p = preview(
            db,
            file,
            ImportScope(
                owner_id=owner_id,
                account_id=account,
                source_ref=ref,
                period=period,
                basis=basis,
                zone="UTC",
                issued=NOW.date(),
                observed=NOW,
                rights="synthetic",
                retain_until=None,
                parser_version="canonical/1",
                mapping_version="reviewed/1",
                original=original,
            ),
        )
        batch = approve(db, p.id, p.revision)
        assert not batch.quarantines
        post(db, batch, batch.revision)
        return db.execute(
            "SELECT id FROM document WHERE source_ref=%s", (ref,)
        ).fetchone()[0]

    def current():
        return report(db, Cut(as_of=NOW, known_revision=revision(), scope=(account,)))

    def setup(fee=None, closing="100", currency="AUD"):
        rows = [("deposit", START - DAY, "100")]
        if fee:
            rows.append(("fee", NOW - DAY, "-" + fee))
        admit(*rows, currency=currency)
        doc = admit(
            ("control", START, "100"), ("control", NOW, closing), currency=currency
        )
        for stream in ("capital", "income", "costs"):
            record_review(
                db,
                owner_id,
                revision(),
                account_id=account,
                document_id=doc,
                locator="page:1/item:1",
                stream=stream,
                starts_at=START,
                ends_at=NOW,
                complete=True,
            )
        return current()

    def save(snapshot, actions=(), due=NEXT_DAY, minutes=12):
        return save_review(
            db,
            owner_id,
            snapshot.cut.known_revision,
            ReviewEntry(
                digest=snapshot.digest,
                reviewed_at=NOW,
                minutes=minutes,
                actions=actions,
                statements=(Statement(account_id=account, due_on=due),) if due else (),
            ),
        )

    def spend(amount, **changes):
        item = Spend(
            **(
                {
                    "obligation_id": uuid4(),
                    "charged_on": MONTH,
                    "category": "service",
                    "provider": "synthetic",
                    "status": "fixed",
                    "currency": "AUD",
                    "amount": amount,
                    "tax": "0",
                    "price_version": "v1",
                }
                | changes
            )
        )
        record_spend(db, owner_id, revision(), item)
        return item

    return SimpleNamespace(
        id=owner_id,
        account=account,
        configure=configure,
        revision=revision,
        current=current,
        admit=admit,
        setup=setup,
        save=save,
        spend=spend,
    )


@pytest.fixture
def outage_not_quiet_case(db, owner):
    x = owner
    x.spend("5")
    estimate = x.spend("6", status="estimate")
    x.spend("7", status="bill", obligation_id=estimate.obligation_id)
    x.spend("3", currency="USD")
    before = x.setup("10", "90")
    risk = next(i for i in review(db, before, NOW).items if i.kind == "drawdown")
    x.save(before, (Action(key=risk.key, action="defer", until=NOW + DAY),))
    last_good = x.current()
    db.execute("INSERT INTO job(work_key) VALUES ('import:fixture')")
    for i in range(3):
        assert run_one(db, NOW + timedelta(minutes=i))
    result = review(db, last_good, NOW + timedelta(minutes=3))
    services = result.budget.service
    return SimpleNamespace(
        committed=str(services.committed),
        billed=str(services.billed),
        unknown_price=services.unknown_price,
        all_clear=result.all_clear,
        first=result.items[0].kind,
        risk_visible=any(
            i.key == risk.key and i.action == "defer" for i in result.items
        ),
    )


def test_outage_not_quiet(outage_not_quiet_case):
    r = outage_not_quiet_case
    assert r.committed == "12" and r.billed == "7" and r.unknown_price
    assert not r.all_clear and r.first == "failed_import" and r.risk_visible


def test_replacement_is_once_and_fenced(db, owner):
    x = owner
    first = x.revision()
    reservation = x.spend("6", status="estimate")
    assert budget(db, MONTH).service.projected == 6
    bill = x.spend("6", status="bill", tax="1", obligation_id=reservation.obligation_id)
    assert record_spend(db, x.id, first, reservation) == first + 1
    assert record_spend(db, x.id, first + 1, bill) == first + 2
    for conflict in (
        bill.model_copy(update={"amount": D(8)}),
        reservation.model_copy(update={"provider": "other"}),
    ):
        with pytest.raises(ValueError):
            record_spend(db, x.id, x.revision(), conflict)
    with pytest.raises(ValueError):
        record_spend(db, uuid4(), 0, bill)
    with pytest.raises(ValueError):
        record_spend(
            db, x.id, first, bill.model_copy(update={"obligation_id": uuid4()})
        )
    assert x.revision() == first + 2
    b = budget(db, NOW.date())
    assert b.service.committed == b.service.billed == 7 and b.service.projected == 0
    assert len(b.lines) == 1 and b.lines[0].replaces and b.lines[0].gross == 7
    assert b.lines[0].spend == bill and b.clear


def test_annual_cash_amortisation_renewal_and_categories(db, owner):
    x = owner
    due = date(2026, 6, 1)
    sub = x.spend("14", tax="1.01", term="annual", renews_on=due)
    x.spend("300", category="trading", status="bill")
    x.spend("20", category="infrastructure")
    b = budget(db, MONTH)
    assert b.service.committed == D("15.01") and b.exhausted and not b.clear
    assert b.trading.billed == 300 and b.infrastructure.projected == 20
    assert b.service.amortised == D("1.250833333333333333")
    months = [
        budget(db, date(2025 + i // 12, 1 + i % 12, 1)).service for i in range(5, 17)
    ]
    assert sum(m.amortised for m in months) == D("15.01")
    assert all(m.committed == 0 for m in months[1:])
    assert budget(db, due).service.amortised == 0
    assert budget(db, due + 40 * DAY).renewals[0].due_on == due
    x.spend("8", charged_on=due, obligation_id=sub.obligation_id, term="annual")
    assert not budget(db, due).renewals and budget(db, due).service.committed == 8


@pytest.mark.parametrize(
    "charge,above,exhausted",
    [("10", False, False), ("10.01", True, False), ("15", True, True)],
)
def test_limits(db, owner, charge, above, exhausted):
    owner.spend(charge)
    owner.spend(None, category="infrastructure")
    b = budget(db, MONTH)
    assert (b.target, b.ceiling) == (10, 15)
    assert (b.above_target, b.exhausted) == (above, exhausted)
    assert b.clear == (not above and not exhausted)
    assert b.infrastructure.unknown_price and not b.service.unknown_price


@pytest.mark.parametrize(
    "changes",
    [{"amount": None}, {"tax": None}, {"price_version": None}, {"currency": "USD"}],
)
def test_unpriced_reservations_block_clearance(db, owner, changes):
    owner.spend(**({"amount": "2"} | changes))
    b = budget(db, MONTH)
    assert not b.clear and b.service.unknown_price and b.lines[0].reason
    assert b.lines[0].aud is None and b.service.amortised is None


@pytest.fixture
def billed_fx(db, owner):
    x = owner
    with db.transaction():
        digest = evidence.store(db, b"synthetic fx", None)
    mark = FX(
        digest=digest,
        locator="page:1",
        source="synthetic",
        licence="fixture",
        currency="USD",
        effective_at=NOW,
        available_at=NOW,
        valid_until=NOW,
        aud_per_unit="1.5",
    )
    record_marks(db, x.id, x.revision(), (mark,))
    x.spend(
        "4",
        tax="1",
        currency="USD",
        fx_id=mark.id,
        charged_on=NOW.date(),
        status="bill",
    )
    return mark


def test_fx_pins_evidence_and_charge_day(db, owner, billed_fx):
    b = budget(db, MONTH)
    assert b.service.billed == D("7.5") and b.lines[0].gross == 5 and b.clear
    owner.spend("2", currency="USD", fx_id=billed_fx.id, charged_on=MONTH)
    assert not budget(db, MONTH).clear
    db.execute(
        "UPDATE blob SET unavailable_at=now() WHERE digest=%s", (billed_fx.digest,)
    )
    assert all(line.aud is None for line in budget(db, MONTH).lines)


def test_budget_uses_utc_for_fx_retention(db, billed_fx):
    with db.transaction():
        utc = db.execute("SELECT now() AT TIME ZONE 'UTC'").fetchone()[0]
        # Put the session on a different date regardless of the test start time.
        if utc.hour < 10:
            db.execute("SET LOCAL TIME ZONE 'Pacific/Pago_Pago'")
        else:
            db.execute("SET LOCAL TIME ZONE 'Pacific/Kiritimati'")
        local = db.execute("SELECT CURRENT_DATE").fetchone()[0]
        assert local != utc.date()
        db.execute(
            "UPDATE blob SET retain_until=%s WHERE digest=%s",
            (min(local, utc.date()), billed_fx.digest),
        )
        result = budget(db, MONTH)
        assert result.clear == (utc.date() < local)
        assert result.lines[0].reason == (
            None if result.clear else "fx_evidence_unavailable"
        )


def test_unknown_limits_and_validation(db, owner):
    owner.configure(owner.revision(), monthly_target_aud=None)
    assert not budget(db, MONTH).clear
    for change in (
        {"amount": 1.1},
        {"tax": "-1"},
        {"fx_id": uuid4()},
        {"renews_on": MONTH},
        {"amount": "1.0000000000000000001"},
    ):
        with pytest.raises(ValidationError):
            owner.spend(**({"amount": "1"} | change))


def test_quiet_statement_due_fy_and_time(db, owner):
    x = owner
    snapshot = x.setup()
    initial = review(db, snapshot, NOW)
    assert not initial.all_clear and any(
        i.kind == "statement_unknown" for i in initial.items
    )
    x.save(snapshot)
    current = x.current()
    quiet = review(db, current, NOW)
    assert quiet.all_clear and quiet.items == () and quiet.fy_end == date(2025, 6, 30)
    assert quiet.statements == (
        Statement(account_id=x.account, due_on=NOW.date() + DAY),
    )
    assert quiet.last_review.reviewed_at == NOW and quiet.last_review.minutes == 12
    assert (
        current.prior.digest == snapshot.digest
        and quiet.last_review.digest == snapshot.digest
    )
    assert review(db, current, NOW + timedelta(hours=2)).fy_end == date(2026, 6, 30)
    due = review(db, current, NOW + DAY)
    assert not due.all_clear and any(i.kind == "statement_due" for i in due.items)
    assert review(db, current, NOW) == quiet
    with pytest.raises(ValueError):
        x.save(snapshot)
    with pytest.raises(ValueError):
        review(db, current, NOW.replace(tzinfo=None))


@pytest.mark.parametrize("reason", ["weights_missing", "price_missing", "fx_missing"])
def test_missing_etf_weights_or_benchmark_quote_prevents_quiet_review(
    db, owner, reason
):
    held = reason == "weights_missing"
    fund = Instrument(
        id=uuid4(),
        issuer_id=uuid4(),
        security_class="ordinary",
        kind="etf",
        quote_currency="AUD" if held else "USD",
        quote_unit="unit",
        multiplier="1",
    )
    owner.configure(
        owner.revision(),
        fund=fund,
        portfolio_benchmark_id=None if held else fund.id,
    )
    if held:
        owner.admit(("buy", NOW, "-100"), quantity="10")
        owner.admit(("control", NOW, None), quantity="10")
    if reason != "price_missing":
        with db.transaction():
            digest = evidence.store(db, b"synthetic prices", None)
        price = Price(
            digest=digest,
            locator="page:1",
            source="synthetic",
            licence="fixture",
            instrument_id=fund.id,
            currency=fund.quote_currency,
            quote_unit=fund.quote_unit,
            price="10",
            unadjusted=True,
            effective_at=NOW,
            available_at=NOW,
            valid_until=NOW,
        )
        record_marks(db, owner.id, owner.revision(), (price,))
    owner.save(owner.setup(closing="0" if held else "100"))
    snapshot = owner.current()
    closing = snapshot.valuation
    assert not closing.exclusions and snapshot.scorecard.drawdown == 0
    if held:
        assert closing.positions[0].weights_reason == reason
    else:
        assert closing.benchmarks[0].reason == reason
    result = review(db, snapshot, NOW)
    assert not result.all_clear
    (alert,) = result.items
    assert alert.kind == "valuation" and alert.reason == reason
    assert alert.evidence_ids == (fund.id,)
    assert alert.account_id == (owner.account if held else None)


def test_dismissal_preserves_dispute_with_evidence(db, owner):
    x = owner
    snapshot = x.setup(closing="110")
    items = review(db, snapshot, NOW).items
    dispute = next(
        i for i in items if i.kind == "reconciliation" and i.amount_aud == 10
    )
    assert dispute.material and dispute.evidence_ids and items[0] == dispute
    x.save(snapshot, (Action(key=dispute.key, action="dismiss"),))
    result = review(db, x.current(), NOW)
    assert not result.all_clear
    kept = next(i for i in result.items if i.key == dispute.key)
    assert kept.action == "dismiss" and kept.evidence_ids == dispute.evidence_ids
    assert result.last_review.actions[0].key == dispute.key


def test_staleness_and_pending_jobs_never_quiet(db, owner):
    x = owner
    x.save(x.setup(), due=NOW.date() + 10 * DAY)
    snapshot = x.current()
    assert review(db, snapshot, NOW + 2 * DAY).all_clear
    stale = review(db, snapshot, NOW + 2 * DAY + timedelta(seconds=1))
    assert not stale.all_clear and stale.items[0].kind == "stale_source"
    db.execute("INSERT INTO job(work_key) VALUES ('import:synthetic')")
    assert not review(db, snapshot, NOW).all_clear
    assert run_one(db, NOW)
    assert review(db, snapshot, NOW).items[0].kind == "failed_import"


def test_drawdown_boundary_expiry_and_supersession(db, owner):
    x = owner
    old = x.setup("10", "90")
    assert old.scorecard.drawdown == D("-0.1")
    alert = next(i for i in review(db, old, NOW).items if i.kind == "drawdown")
    x.save(
        old,
        (Action(key=alert.key, action="defer", until=NOW + DAY),),
        due=NOW.date() + 2 * DAY,
    )
    assert not review(db, old, NOW).all_clear
    after = review(db, x.current(), NOW + DAY)
    assert (
        not after.all_clear
        and after.items[0].key == alert.key
        and after.items[0].action is None
    )
    x.configure(x.revision(), drawdown_review="0.11")
    assert review(db, x.current(), NOW).all_clear
    x.configure(x.revision(), drawdown_review=None, source_validity_days=None)
    unknown = review(db, x.current(), NOW)
    assert {i.kind for i in unknown.items} >= {"drawdown_unknown", "validity_unknown"}
    assert not unknown.all_clear


def test_effective_limits_with_constant_cash_month(db, owner):
    x = owner
    x.spend("10")
    x.configure(
        x.revision(),
        effective=Interval(start=MONTH + 14 * DAY, end=None),
        monthly_ceiling_aud="10",
    )
    early, late = budget(db, MONTH), budget(db, NOW.date())
    assert early.service == late.service and early.clear and not late.clear
    assert early.policy_date == MONTH and late.policy_date == NOW.date()
    assert late.exhausted and not late.above_target
    assert review(db, x.setup(), NOW).budget == late


@pytest.mark.parametrize("updated", [None, NOW.date() + DAY])
def test_bill_renewal_and_overdue_review(db, owner, updated):
    x = owner
    fixed = x.spend("3", renews_on=NOW.date() - DAY)
    x.spend("4", status="bill", obligation_id=fixed.obligation_id, renews_on=updated)
    x.save(x.setup())
    result = review(db, x.current(), NOW)
    assert result.budget.renewals[0].due_on == (updated or fixed.renews_on)
    assert result.all_clear == (updated is not None)
    if not updated:
        assert result.items[0].kind == "renewal_due"


@pytest.mark.parametrize("delay", [0, 1])
def test_bill_clears_same_month_renewal_on_or_after_due_date(db, owner, delay):
    due = MONTH + 14 * DAY
    fixed = owner.spend("3", renews_on=due)
    owner.spend(
        "4",
        status="bill",
        obligation_id=fixed.obligation_id,
        charged_on=due + delay * DAY,
    )
    owner.save(owner.setup())
    result = review(db, owner.current(), NOW)
    assert result.budget.service.billed == 4
    assert result.budget.renewals == () and result.all_clear


def test_unknown_annual_price_months_one_twelve_thirteen(db, owner):
    owner.spend(None, term="annual")
    first = budget(db, MONTH)
    last = budget(db, date(2026, 5, 31))
    after = budget(db, date(2026, 6, 1))
    assert not first.clear and first.service.unknown_cash
    assert (
        not last.clear and last.service.unknown_price and not last.service.unknown_cash
    )
    assert last.service.amortised is None and last.service.committed == 0
    assert (
        after.clear and after.service.amortised == 0 and not after.service.unknown_price
    )


def test_review_is_atomic_and_revision_bound(db, owner):
    x = owner
    snapshot = x.setup()
    with pytest.raises(ValueError):
        x.save(snapshot, (Action(key=uuid4(), action="dismiss"),))
    with pytest.raises(ValueError):
        x.save(snapshot, (Action(key=uuid4(), action="defer", until=NOW),))
    assert x.revision() == snapshot.cut.known_revision
    assert x.current().prior is None
    x.save(snapshot)
    fresh = x.current()
    assert review(db, fresh, NOW).all_clear
    x.spend("1")
    assert review(db, fresh, NOW).items[0].reason == "report_not_current"
    with pytest.raises(ValueError):
        review(db, fresh.model_copy(update={"input_hashes": ()}), NOW)
    latest = x.current()
    db.execute(
        "UPDATE blob SET unavailable_at=now() WHERE digest=%s",
        (latest.input_hashes[0],),
    )
    assert review(db, latest, NOW).items[0].reason == "evidence_unavailable"


@pytest.mark.parametrize("end", ["coverage", "ownership"])
def test_lapsed_account_blocks_current_review(db, owner, end):
    x = owner
    x.configure(x.revision(), **{end: Interval(start=date(2025, 1, 1), end=NEXT_DAY)})
    x.save(x.setup(), due=NEXT_DAY + DAY)
    snapshot = x.current()
    assert review(db, snapshot, NOW).all_clear
    result = review(db, snapshot, NOW + DAY)
    assert not result.all_clear and result.items[0].account_id == x.account


@pytest.mark.parametrize("currency", ["AUD", "USD"])
def test_live_netting_and_shortfall_only_not_historical_flow(db, owner, currency):
    x = owner
    with db.transaction():
        digest = evidence.store(db, b"synthetic liquidity", None)
    citation = {
        "source": "synthetic",
        "locator": "page:1",
        "licence": "fixture",
        "digest": digest,
        "currency": currency,
    }
    if currency == "USD":
        historical = FX(
            **citation,
            effective_at=START - 2 * DAY,
            available_at=START - 2 * DAY,
            valid_until=START,
            aud_per_unit="1",
        )
        fresh = FX(
            **citation,
            effective_at=NOW,
            available_at=NOW,
            valid_until=NOW + DAY,
            aud_per_unit="1",
        )
        record_marks(db, x.id, x.revision(), (historical, fresh))
    x.save(x.setup(currency=currency))
    snapshot = x.current()
    if currency == "USD":
        assert historical in [o.mark for o in snapshot.valuation.observations]
    quiet = review(db, snapshot, NOW)
    assert quiet.all_clear and snapshot.valuation.free_cash_aud is None
    x.admit(("control", NOW, "100"), basis="available", currency=currency)
    key = next(
        c.control_id
        for c in x.current().valuation.reconciliation.checks
        if c.basis == "available"
    )
    note = Netting(
        **citation,
        effective_at=NOW,
        available_at=NOW,
        valid_until=NOW,
        account_id=x.account,
        control_id=key,
        remaining_obligations="107",
        remaining_reserves="0",
        remaining_settled_reserves="0",
    )
    record_marks(db, x.id, x.revision(), (note,))
    snapshot = x.current()
    assert (
        snapshot.valuation.free_cash_aud == 0
        and snapshot.valuation.cash[0].shortfall == 7
    )
    result = review(db, snapshot, NOW)
    assert not result.all_clear
    item = next(i for i in result.items if i.kind == "cash_shortfall")
    assert (
        item.currency == currency
        and item.native_amount == 7
        and note.id in item.evidence_ids
    )
    assert item.material is (True if currency == "AUD" else None)
    stale = review(db, snapshot, NOW + timedelta(seconds=1))
    assert (
        stale.items[0].kind == "stale_source" and note.id in stale.items[0].evidence_ids
    )
