import csv
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from desk.db import Cut
from desk.imports import HEADER, ImportScope, approve, preview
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


@pytest.fixture
def ledger(db, tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(tmp_path / "blobs"))
    period = Interval(start=date(2024, 6, 1), end=date(2024, 8, 1))
    account = Account(
        id=uuid4(),
        provider="synthetic",
        entity="fixture",
        product="fixture",
        private_key=uuid4(),
        masked_label="test",
        mode="real",
        kind="native",
        coverage=period,
        exclusion_reason=None,
        ownership=Ownership(
            status="verified_sole", effective=period, evidence_id=uuid4(), share="1"
        ),
    )
    security = Instrument(
        id=uuid4(),
        issuer_id=uuid4(),
        security_class="ordinary",
        kind="equity",
        quote_currency="AUD",
        quote_unit="share",
        multiplier="1",
    )
    foreign = security.model_copy(update={"id": uuid4(), "quote_currency": "USD"})
    draft = MandateDraft(
        owner_id=uuid4(),
        expected_revision=0,
        effective=period,
        accounts=(account,),
        restrictions=(),
        instruments=(security, foreign),
        mandate=Mandate(
            residency="unknown",
            income_definition="unknown",
            source_validity_days=None,
            review_minutes=None,
            monthly_target_aud=None,
            monthly_ceiling_aud=None,
        ),
        aliases=(
            AliasAssignment(
                id=uuid4(),
                namespace="ticker",
                venue="XNYS",
                value="USD",
                instrument_id=foreign.id,
                effective=period,
            ),
            AliasAssignment(
                id=uuid4(),
                namespace="ticker",
                venue="XNYS",
                value="SYN",
                instrument_id=security.id,
                effective=period,
            ),
        ),
    )
    onboard(db, draft)

    def admit(*rows):
        scope = ImportScope(
            owner_id=draft.owner_id,
            account_id=account.id,
            source_ref=str(uuid4()),
            period=period,
            basis="trade_date",
            zone="America/New_York",
            issued=period.end,
            observed=datetime(2024, 8, 2, tzinfo=UTC),
            rights="synthetic",
            retain_until=None,
            parser_version="canonical/1",
            mapping_version="reviewed/1",
        )
        path = tmp_path / "fixture.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, HEADER.split(","))
            writer.writeheader()
            for i, row in enumerate(rows, 2):
                writer.writerow(
                    {
                        "account_ref": str(account.id),
                        "source_ref": scope.source_ref,
                        "locator": f"line:{i}",
                        "group_ref": f"group-{i}",
                        "effective_date": "2024-06-20",
                        "currency": "AUD",
                        "details_json": "{}",
                    }
                    | row
                )
        p = preview(db, path, scope)
        batch = approve(db, p.id, p.revision)
        assert not batch.quarantines
        return batch

    def cut(revision, instant="2024-07-05T00:00:00Z"):
        return Cut(
            as_of=datetime.fromisoformat(instant),
            known_revision=revision,
            scope=(account.id,),
        )

    def record(*rows):
        from desk.journal import post, replay

        batch = admit(*rows)
        return replay(db, cut(post(db, batch, batch.revision)))

    return SimpleNamespace(
        admit=admit, cut=cut, record=record, security=security.id, foreign=foreign.id
    )


def row(
    kind,
    ref,
    day,
    gross=None,
    quantity=None,
    *,
    fee=None,
    currency="AUD",
    instrument="XNYS:SYN",
    group=None,
    **details,
):
    return {
        "kind": kind,
        "external_id": ref,
        "effective_date": f"2024-06-{day:02}",
        "gross": gross,
        "quantity": quantity,
        "currency": currency if gross is not None else None,
        "instrument_ref": instrument,
        "fee": fee,
        "group_ref": group or ref,
        "details_json": json.dumps(details),
    }


BUY = row("buy", "lot", 2, "-30", "3", price="10", fee="0")
SPLIT = row("split", "split", 3, numerator="2", denominator="1")
DIV = row(
    "dividend", "div", 3, "10", currency="USD", instrument="XNYS:USD", withheld="2"
)
OPEN = row("opening_units", "open", 1, quantity="3")
PERIOD = {"start": "2024-06-01", "end": "2024-07-01"}


def drp(direct, cost="-8"):
    return row(
        "drp",
        "drp",
        3,
        cost,
        "0.5",
        currency="USD",
        instrument="XNYS:USD",
        fee="0",
        distribution_ref="div",
        direct=direct,
    )


def adjust(amount="3", ref="am1", **extra):
    return row(
        "basis_adjustment",
        ref,
        4,
        amount,
        authority="synthetic",
        period=PERIOD,
        allocation_ref="lot",
        **extra,
    )


def sell(q="2", day=5, ref="sale", lot="lot"):
    return row(
        "sell", ref, day, str(10 * int(q)), "-" + q, price="10", fee="1", parcel_ref=lot
    )


@pytest.fixture
def late_amma_case(db, ledger):
    from desk.journal import replay
    from desk.lots import inventory

    before = ledger.record(BUY, SPLIT)
    after = ledger.record(adjust())
    old = replay(db, before.cut)
    assert old.digest == before.digest
    assert str(after.balance("units", ledger.security)) == "6"
    assert after.balance("settled", "AUD") is None
    (original,) = inventory(before).lots
    (lot,) = inventory(after).lots
    assert lot.acquired == date(2024, 6, 2) and lot.id == original.id
    assert str(lot.units) == "6" and str(lot.native_cost) == "30"
    assert lot.lineage == tuple(e.logical_id for e in after.events)
    book = ledger.record(DIV, drp(False))
    (income,) = inventory(book).income
    return SimpleNamespace(
        old_basis=str(original.basis_aud),
        new_basis=str(lot.basis_aud),
        old_replay_basis=str(inventory(old).lots[0].basis_aud),
        gross=str(income.gross),
        withheld=str(income.withheld),
        reinvested=str(income.reinvested),
        cash_change=str(book.balance("settled", "USD")),
    )


def test_late_amma(late_amma_case):
    r = late_amma_case
    assert (r.old_basis, r.new_basis, r.old_replay_basis) == ("30", "33", "30")
    assert (r.gross, r.withheld, r.reinvested, r.cash_change) == ("10", "2", "8", "0")


def test_foreign_direct_drp(ledger):
    from desk.lots import inventory

    book = ledger.record(drp(True), DIV)
    assert book.balance("settled", "USD") is None
    assert str(book.balance("drp_clearing", "USD")) == "0"
    assert str(book.balance("withholding", "USD")) == "2"
    assert str(book.balance("income", "USD")) == "-10"
    result = inventory(book)
    (lot,) = result.lots
    (payment,) = result.income
    assert payment.drp_id == lot.id and payment.id in lot.lineage
    assert lot.basis_aud is None and str(lot.native_cost) == "8"
    assert str(lot.units) == "0.5" and str(payment.net_cash) == "0"


def test_sale_replays_partial_disposal_when_late_adjustment_precedes_it(db, ledger):
    from desk.journal import replay
    from desk.lots import inventory

    before = ledger.record(BUY, SPLIT, sell())
    result = inventory(ledger.record(adjust()))
    (lot,) = result.lots
    (sale,) = result.sales
    assert sale.lot_id == lot.id
    assert (str(lot.units), str(lot.basis_aud)) == ("4", "22")
    assert (str(sale.basis_aud), str(sale.native_cost), str(sale.proceeds)) == (
        "11",
        "10",
        "19",
    )
    assert str(inventory(replay(db, before.cut)).sales[0].basis_aud) == "10"


def test_oversell_seven(ledger):
    with pytest.raises(ValueError, match="negative"):
        ledger.record(BUY, SPLIT, sell("7"))


def test_opening_basis_unknown(ledger):
    from desk.lots import inventory

    (lot,) = inventory(ledger.record(OPEN)).lots
    assert lot.basis_aud is lot.native_cost is lot.acquired is None
    assert lot.basis_reason == "opening_basis_unknown"


def test_negative_basis_after_prior_partial_sale(db, ledger):
    from desk.journal import post, replay

    before = ledger.record(BUY, sell("2", 3))
    batch = ledger.admit(adjust("-11"))
    with pytest.raises(ValueError, match="negative basis"):
        post(db, batch, batch.revision)
    assert db.execute("SELECT revision FROM owner").fetchone() == (batch.revision,)
    assert replay(db, before.cut).digest == before.digest


def test_exact_remainder_and_fees(ledger):
    from desk.lots import inventory

    booked = ledger.record(
        BUY | {"fee": "1"}, sell("1"), sell("1", 6, "s2"), sell("1", 7, "s3")
    )
    result = inventory(booked)
    assert [str(s.basis_aud) for s in result.sales] == [
        "10.333333333333333333",
        "10.333333333333333334",
        "10.333333333333333333",
    ]
    assert sum(s.native_cost for s in result.sales) == Decimal(31)
    assert all(str(s.proceeds) == "9" for s in result.sales)
    assert result.lots[0].basis_aud == result.lots[0].units == 0


def test_missing_selection_is_not_fifo(ledger):
    from desk.lots import inventory

    second = BUY | {"external_id": "another"}
    book = ledger.record(BUY, second, sell(lot=None))
    result = inventory(book)
    assert str(book.balance("units", ledger.security)) == "4"
    (sale,) = result.sales
    assert sale.lot_id is sale.basis_aud is sale.native_cost is None
    assert str(sale.units) == "2" and str(sale.proceeds) == "19"
    assert sale.basis_reason == "selection_missing"
    (pool,) = result.unresolved
    assert str(pool.units) == "4" and set(pool.lot_ids) == {
        lot.id for lot in result.lots
    }
    assert all(lot.basis_aud is lot.units is None for lot in result.lots)


def test_reject_double_allocation_even_with_enough_total_units(ledger):
    with pytest.raises(ValueError, match="allocation"):
        ledger.record(BUY, BUY | {"external_id": "another"}, sell(), sell("2", 6, "s2"))


def test_same_day_order_needs_evidence(ledger):
    with pytest.raises(ValueError, match="ambiguous"):
        ledger.record(BUY, SPLIT, sell(day=4), adjust())


def test_stored_split_cannot_silently_change_with_backfill(ledger):
    ledger.record(BUY, SPLIT)
    with pytest.raises(ValueError, match="split"):
        ledger.record(BUY | {"external_id": "another"})


def test_cash_income_and_residual(ledger):
    from desk.lots import inventory

    interest = row(
        "interest", "i", 6, "4", instrument=None, payment="2024-06-06", withheld="1"
    )
    book = ledger.record(DIV, drp(True, "-7.75"), interest)
    dividend, paid = inventory(book).income
    assert str(book.balance("settled", "USD")) == str(dividend.net_cash) == "0.25"
    assert book.balance("drp_clearing", "USD") == 0
    assert str(book.balance("settled", "AUD")) == str(paid.net_cash) == "3"
    assert str(paid.gross) == "4" and str(paid.withheld) == "1"


@pytest.mark.parametrize(
    "bad", [drp(None), drp(False, "-9"), drp(True) | {"currency": "AUD"}]
)
def test_invalid_reinvestment_rejected(ledger, bad):
    with pytest.raises(ValueError):
        ledger.record(DIV, bad)


def test_void_income_retires_linked_drp_atomically(db, ledger):
    from desk.journal import replay, void

    before = ledger.record(DIV, drp(True))
    rev = void(
        db, before.events[0].id, "synthetic cancellation", before.cut.known_revision
    )
    assert not replay(db, ledger.cut(rev)).events
    assert replay(db, before.cut).digest == before.digest


DIST = row("distribution", "dist", 3, "10", withheld="2", franking="1")


def statement(n, amount, component, previous=None):
    basis = adjust(amount, "a" + n, supersedes="a" + previous if previous else None) | {
        "group_ref": "annual"
    }
    classification = row(
        "classification",
        "c" + n,
        4,
        component,
        group="annual",
        authority="synthetic",
        period=PERIOD,
        allocation_ref="dist",
        component="return_of_capital",
        supersedes="c" + previous if previous else None,
    )
    return basis, classification


def test_annual_group_supersedes_in_place_without_cash(db, ledger):
    from desk.journal import is_stale, replay
    from desk.lots import inventory

    before = ledger.record(BUY, DIST, *statement("1", "1", "2"))
    early = ledger.cut(before.cut.known_revision, "2024-06-04T04:00:00Z")
    assert not is_stale(db, before.cut)
    after = ledger.record(*statement("2", "3", "4", "1"))
    assert (
        is_stale(db, before.cut)
        and not is_stale(db, after.cut)
        and not is_stale(db, early)
    )
    assert replay(db, before.cut).digest == before.digest
    for book, basis, amount, version in ((before, "31", "2", 1), (after, "33", "4", 2)):
        result = inventory(book)
        assert str(book.balance("settled", "AUD")) == "8"
        (income,) = result.income
        assert str(income.franking) == "1" and str(income.gross) == "10"
        (item,) = income.classifications
        assert (
            item.data.details.component == "return_of_capital"
            and str(item.data.gross) == amount
        )
        assert str(result.lots[0].basis_aud) == basis
        assert item.version == len(item.evidence) == version
    assert {e.logical_id for e in after.events} == {e.logical_id for e in before.events}


@pytest.mark.parametrize("partial", [True, False])
def test_bad_correction_remains_pending_and_flags_reports(db, ledger, partial):
    from desk.journal import is_stale, post, replay
    from desk.lots import inventory

    before = ledger.record(BUY, DIST, *statement("1", "1", "2"), sell("2", 3))
    replacement = statement("2", "-11", "4", "1")
    batch = ledger.admit(*(replacement[:1] if partial else replacement))
    with pytest.raises(ValueError, match="group" if partial else "negative basis"):
        post(db, batch, batch.revision)
    assert db.execute("SELECT revision FROM owner").fetchone() == (batch.revision,)
    latest = replay(db, ledger.cut(batch.revision))
    assert is_stale(db, before.cut)
    assert "pending_adjustment" in {g.reason for g in latest.gaps}
    assert str(inventory(latest).lots[0].basis_aud) == "11"
    assert replay(db, before.cut).digest == before.digest


def test_corroboration_does_not_adjust_twice_and_overlap_stays_pending(db, ledger):
    from desk.journal import post, replay
    from desk.lots import inventory

    original = ledger.record(BUY, adjust())
    same = ledger.record(adjust())
    assert len(same.events[-1].evidence) == 2
    assert str(inventory(same).lots[0].basis_aud) == "33"
    other = ledger.admit(adjust(ref="other") | {"effective_date": "2024-06-05"})
    with pytest.raises(ValueError, match="overlapping"):
        post(db, other, other.revision)
    current = replay(db, ledger.cut(other.revision))
    assert "pending_adjustment" in {gap.reason for gap in current.gaps}
    assert str(inventory(current).lots[0].basis_aud) == "33"
    assert replay(db, original.cut).digest == original.digest


def test_distinct_components_and_consecutive_periods_survive_correction(db, ledger):
    from desk.journal import replay
    from desk.lots import inventory

    first = adjust(component="first")
    separate = adjust("1", "am2", component="second")
    previous = row(
        "basis_adjustment",
        "previous",
        3,
        "2",
        authority="synthetic",
        period={"start": "2024-06-01", "end": "2024-06-04"},
        allocation_ref="lot",
        component="first",
    )

    def later(movement):
        details = json.loads(movement["details_json"])
        details["period"]["start"] = "2024-06-04"
        return movement | {"details_json": json.dumps(details)}

    before = ledger.record(BUY, previous, later(first), separate)
    after = ledger.record(
        later(adjust("5", "am3", component="first", supersedes="am1"))
    )
    assert str(inventory(after).lots[0].basis_aud) == "38"
    assert str(inventory(replay(db, before.cut)).lots[0].basis_aud) == "36"
    with pytest.raises(ValueError, match="reference"):
        ledger.record(later(adjust("6", "am4", component="first", supersedes="am1")))


def test_evidenced_sequence_orders_adjustment_before_sale(ledger):
    from desk.lots import inventory

    sale = sell(day=4) | {
        "details_json": json.dumps({"price": "10", "parcel_ref": "lot", "sequence": 2})
    }
    book = ledger.record(BUY, SPLIT, sale, adjust(sequence=1))
    assert str(inventory(book).sales[0].basis_aud) == "11"


def test_date_only_must_order_against_every_intraday_fill(ledger):
    def timed(ref, hour, sequence):
        return row(
            "buy",
            ref,
            4,
            "-30",
            "3",
            fee="0",
            price="10",
            executed_at=f"2024-06-04T{hour}:00:00-04:00",
            sequence=sequence,
        )

    with pytest.raises(ValueError, match="ambiguous"):
        ledger.record(timed("lot", 10, None), timed("other", 11, 2), adjust(sequence=3))


def test_split_after_depleted_unresolved_pool(ledger):
    from desk.lots import inventory

    book = ledger.record(
        BUY,
        sell("3", 3, lot=None),
        BUY | {"external_id": "next", "effective_date": "2024-06-04"},
        SPLIT | {"effective_date": "2024-06-05"},
    )
    result = inventory(book)
    assert result.unresolved[0].units == 0
    assert str(result.lots[-1].units) == "6"
    assert "selection_missing" in {gap.reason for gap in book.gaps}


def test_foreign_sale_preserves_separate_fees_without_invented_conversion(ledger):
    from desk.lots import inventory

    foreign = {"instrument_ref": "XNYS:USD", "currency": "USD"}
    book = ledger.record(BUY | foreign | {"fee": "3"}, sell() | foreign)
    (lot,) = inventory(book).lots
    (sale,) = inventory(book).sales
    assert (str(lot.consideration), str(lot.fee), str(lot.native_cost)) == (
        "30",
        "3",
        "11",
    )
    assert (
        str(sale.gross),
        str(sale.fee),
        str(sale.proceeds),
        str(sale.native_cost),
    ) == ("20", "1", "19", "22")
    assert (
        lot.basis_aud is sale.basis_aud is None
        and sale.basis_reason == "aud_basis_unknown"
    )


def test_adjustment_does_not_establish_missing_opening_basis(ledger):
    with pytest.raises(ValueError, match="reviewed AUD basis"):
        ledger.record(OPEN | {"external_id": "lot"}, adjust())


def test_interest_payment_needs_no_native_id(ledger):
    from desk.lots import inventory

    interest = row(
        "interest",
        None,
        3,
        "1.23",
        instrument=None,
        group="i",
        payment="2024-06-03",
        withheld="0",
    )
    assert str(inventory(ledger.record(interest)).income[0].net_cash) == "1.23"


def test_bridge_replays_against_replaced_opening_before_existing_split(db, ledger):
    from desk.journal import replace_opening, replay
    from desk.lots import inventory

    opening = ledger.record(
        OPEN | {"effective_date": "2024-06-03"},
        SPLIT | {"effective_date": "2024-06-04"},
    )
    history = ledger.admit(BUY)
    rev = replace_opening(
        db, history, opening.events[0].id, "synthetic bridge", history.revision
    )
    (lot,) = inventory(replay(db, ledger.cut(rev))).lots
    assert str(lot.units) == "6" and str(lot.basis_aud) == "30"
    assert replay(db, opening.cut).digest == opening.digest


def test_corroboration_before_amendment_cannot_rewrite_old_cut(db, ledger):
    from desk.journal import post, replay

    ledger.record(BUY, adjust())
    replacement = adjust("5", "am2", supersedes="am1")
    decision = ledger.admit(replacement)
    before = ledger.record(replacement)
    rev = post(db, decision, before.cut.known_revision)
    assert len(replay(db, ledger.cut(rev)).events[-1].evidence) == 3
    assert replay(db, before.cut).digest == before.digest


def test_unordered_rounding_remainder_cannot_pick_a_parcel_by_uuid(ledger):
    first = row("buy", "a", 2, "-1", "1", fee="0", price="1")
    second = first | {"external_id": "b", "group_ref": "b"}
    reverse = row("split", "reverse", 3, numerator="1", denominator="3")
    with pytest.raises(ValueError, match="ambiguous"):
        ledger.record(first, second, reverse)


def test_sequenced_reverse_split_keeps_exact_total_and_cost(ledger):
    from desk.lots import inventory

    first = row("buy", "a", 2, "-1", "1", fee="0", price="1", sequence=1)
    second = row("buy", "b", 2, "-1", "1", fee="0", price="1", sequence=2)
    reverse = row("split", "reverse", 3, numerator="1", denominator="3")
    book = ledger.record(second, first, reverse)
    a, b = inventory(book).lots
    assert (
        str(a.units) == "0.333333333333333333"
        and str(b.units) == "0.333333333333333334"
    )
    assert a.units + b.units == book.balance("units", ledger.security)
    assert a.basis_aud == b.basis_aud == 1


def test_replacement_group_cannot_rebook_cash(db, ledger):
    from desk.journal import post, replay

    before = ledger.record(BUY, DIST, *statement("1", "1", "2"))
    duplicate = DIST | {"external_id": "fresh-id", "group_ref": "annual"}
    batch = ledger.admit(*statement("2", "3", "4", "1"), duplicate)
    with pytest.raises(ValueError, match="replacement group"):
        post(db, batch, batch.revision)
    assert str(replay(db, ledger.cut(batch.revision)).balance("settled", "AUD")) == "8"
    assert replay(db, before.cut).digest == before.digest


def test_ambiguous_parcel_reference_rejected(ledger):
    second = row("buy", "lot", 2, "-30", "3", fee="0", price="10", component="second")
    with pytest.raises(ValueError, match="ambiguous scoped"):
        ledger.record(BUY, second, sell())
