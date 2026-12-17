import csv
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from desk.db import Cut
from desk.imports import HEADER, ImportScope, approve, preview
from desk.journal import post, replay, void
from desk.lots import inventory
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
    period = Interval(start=date(2024, 6, 1), end=date(2024, 7, 1))

    def account(kind):
        return Account(
            id=uuid4(),
            provider="synthetic",
            entity="fixture",
            product="fixture",
            private_key=uuid4(),
            masked_label="test",
            mode="real",
            kind=kind,
            coverage=period,
            exclusion_reason=None,
            ownership=Ownership(
                status="verified_sole", effective=period, evidence_id=uuid4(), share="1"
            ),
        )

    plan, broker, mirror = account("native"), account("native"), account("mirror")
    security = Instrument(
        id=uuid4(),
        issuer_id=uuid4(),
        security_class="ordinary",
        kind="equity",
        quote_currency="AUD",
        quote_unit="share",
        multiplier="1",
    )
    draft = MandateDraft(
        owner_id=uuid4(),
        expected_revision=0,
        effective=period,
        accounts=(plan, broker, mirror),
        restrictions=(),
        instruments=(security,),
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
                venue="XASX",
                value="SYN",
                instrument_id=security.id,
                effective=period,
            ),
        ),
    )
    onboard(db, draft)

    def admit(account_id, *rows):
        scope = ImportScope(
            owner_id=draft.owner_id,
            account_id=account_id,
            source_ref=str(uuid4()),
            period=period,
            basis="trade_date",
            zone="UTC",
            issued=period.end,
            observed=datetime(2024, 7, 2, tzinfo=UTC),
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
                        "account_ref": str(account_id),
                        "source_ref": scope.source_ref,
                        "locator": f"line:{i}",
                        "group_ref": row["external_id"],
                    }
                    | row
                )
        p = preview(db, path, scope)
        return approve(db, p.id, p.revision)

    def book(revision, day=30, scope=(plan.id, broker.id)):
        return replay(
            db,
            Cut(
                as_of=datetime(2024, 6, day, tzinfo=UTC),
                known_revision=revision,
                scope=scope,
            ),
        )

    def record(account_id, *rows):
        batch = admit(account_id, *rows)
        assert not batch.quarantines
        return book(post(db, batch, batch.revision))

    return SimpleNamespace(
        plan=plan.id,
        broker=broker.id,
        mirror=mirror.id,
        security=security.id,
        admit=admit,
        book=book,
        record=record,
    )


def row(kind, ref, day, units=None, gross=None, currency="AUD", fee=None, **details):
    return {
        "kind": kind,
        "external_id": ref,
        "effective_date": f"2024-06-{day:02}",
        "quantity": units,
        "instrument_ref": "XASX:SYN" if units else None,
        "gross": gross,
        "currency": currency if gross else None,
        "fee": fee,
        "details_json": json.dumps(details),
    }


def award(action, day, units="10", tranche="a", **details):
    return row(
        "award",
        action + tranche + str(day),
        day,
        units,
        plan="p",
        grant="g",
        tranche=tranche,
        action=action,
        **details,
    )


def move(other, amount, day, *, cash=False, reference="move", ref=None, **details):
    return row(
        "transfer",
        ref or reference,
        day,
        None if cash else amount,
        amount if cash else None,
        currency="USD",
        counterparty_ref=str(other),
        reference=reference,
        **details,
    )


ALLOCATION = award("allocation", 1, restriction="restricted", expiry="2025-01-01")
VEST = award("vest", 2)
DELIVERY = award("delivery", 3, gross="120")


@pytest.fixture
def award_transfer_case(ledger):
    from desk.awards import awards
    from desk.transfers import match

    x = ledger
    before = x.record(
        x.plan,
        ALLOCATION,
        VEST,
        DELIVERY,
        award("allocation", 1, "3", "b"),
        move(x.broker, "-4", 5, parcel_ref="deliverya3"),
        row("fee", "charge", 5, gross="-1", currency="USD"),
        move(x.broker, "-40", 5, cash=True, reference="cash"),
    )
    after = x.record(
        x.broker,
        move(x.plan, "4", 8),
        move(x.plan, "40", 8, cash=True, reference="cash"),
    )
    inv = inventory(after)
    return SimpleNamespace(
        plan_owned=after.balance("units", x.security, x.plan),
        broker_owned=after.balance("units", x.security, x.broker),
        consolidated=after.balance("units", x.security),
        liquid=sum(
            l.units for l in inv.lots if l.restriction == "cleared" and l.clearance
        ),
        realised=sum(s.proceeds for s in inv.sales),
        original_date_preserved=all(l.acquired == date(2024, 6, 3) for l in inv.lots),
        before=before,
        after=after,
        inv=inv,
        states={s.tranche: s for s in awards(after)},
        transfers=match(after),
    )


def test_award_transfer(award_transfer_case):
    r = award_transfer_case
    assert (r.plan_owned, r.broker_owned, r.consolidated) == (6, 4, 10)
    assert r.liquid == 0 and r.realised == 0 and r.original_date_preserved
    assert len(r.inv.lots) == 2 and not r.inv.sales and not r.inv.income
    a, b = r.states["a"], r.states["b"]
    assert (a.allocated, a.vested, a.delivered, a.released) == (10, 10, 10, 0)
    assert (b.allocated, b.vested, b.delivered) == (3, 0, 0)
    assert a.expiry == date(2025, 1, 1) and a.tax_point is None and not a.ess_refs
    assert len(a.delivery_ids) == 1
    assert sorted(str(l.native_cost) for l in r.inv.lots) == ["48", "72"]
    for lot in r.inv.lots:
        assert lot.restriction == "restricted" and not lot.clearance
        assert lot.award_id == a.delivery_ids[0] == lot.lineage[0]
        assert lot.basis_aud is None and lot.basis_reason == "ess_basis_unknown"
    assert r.after.balance("compensation_value", "AUD") == 120
    assert r.after.balance("settled", "AUD") is None
    assert (
        r.after.balance("settled", "USD") == -1
        and r.after.balance("expense", "USD") == 1
    )
    assert r.after.balance("external_capital", "USD") is None
    assert len(r.transfers) == 2 and not r.after.gaps
    assert all(t.flow == 0 and t.transit == 0 for t in r.transfers)


def test_transit_is_known_only_with_a_pair_and_only_between_dates(
    ledger, award_transfer_case
):
    from desk.transfers import match

    x, r = ledger, award_transfer_case
    assert not match(r.before) and {g.reason for g in r.before.gaps} == {
        "transfer_unmatched"
    }
    assert x.book(r.before.cut.known_revision).digest == r.before.digest
    between = x.book(r.after.cut.known_revision, 7)
    assert (
        between.balance("transit", x.security) == 4
        and between.balance("transit", "USD") == 40
    )
    assert between.balance("units", x.security) == 6
    assert r.after.balance("transit", x.security) == 0
    assert sorted(t.transit for t in match(between)) == [4, 40]
    (lot,) = inventory(between).transit
    assert (lot.units, lot.native_cost, lot.restriction) == (4, 48, "restricted")
    assert not inventory(r.after).transit
    assert not match(x.book(r.after.cut.known_revision, 4))


def test_scope_flows_and_incoming_lineage(ledger, award_transfer_case):
    from desk.transfers import match

    x, r = ledger, award_transfer_case
    for account, sign in [(x.plan, -1), (x.broker, 1)]:
        book = x.book(r.after.cut.known_revision, scope=(account,))
        assert {e.account_id for e in book.events} == {account}
        assert {t.commodity: t.flow for t in match(book)} == {
            x.security: sign * 4,
            "USD": sign * 40,
        }
        assert not any(t.transit for t in match(book)) and not book.gaps
        (lot,) = inventory(book).lots
        assert (
            lot.restriction == "restricted"
            and lot.award_id == r.states["a"].delivery_ids[0]
        )
        assert lot.units == book.balance("units", x.security)


def test_missing_delivery_value_does_not_erase_units_or_invent_basis(ledger):
    from desk.awards import awards

    x = ledger
    book = x.record(x.plan, ALLOCATION, award("delivery", 3))
    (state,) = awards(book)
    (lot,) = inventory(book).lots
    assert lot.units == state.delivered == book.balance("units", x.security) == 10
    assert (
        state.vested == 0
        and state.tax_point is None
        and lot.restriction == "restricted"
    )
    assert (
        lot.native_cost
        is lot.basis_aud
        is book.balance("compensation_value", "AUD")
        is None
    )
    assert [g.reason for g in book.gaps] == ["compensation_value_missing"]


def test_release_and_clearance_are_independent_and_follow_descendants(
    ledger, award_transfer_case
):
    from desk.awards import awards

    x, r = ledger, award_transfer_case
    release = x.record(x.plan, award("release", 10, restriction="cleared"))
    assert all(
        l.restriction == "cleared" and not l.clearance for l in inventory(release).lots
    )
    cleared = x.record(x.plan, award("clearance", 11, ess_ref="evidence"))
    state = next(s for s in awards(cleared) if s.tranche == "a")
    assert (
        state.clearance and state.ess_refs == ("evidence",) and state.tax_point is None
    )
    assert all(l.clearance for l in inventory(cleared).lots)
    assert (
        inventory(x.book(cleared.cut.known_revision, scope=(x.broker,)))
        .lots[0]
        .clearance
    )
    assert x.book(r.after.cut.known_revision).digest == r.after.digest


def test_memo_actions_are_not_wealth_or_delivery(ledger):
    from desk.awards import awards

    x = ledger
    book = x.record(
        x.plan,
        ALLOCATION,
        award("lapse", 2, "2"),
        award("vest", 3, "8"),
        award("withholding", 4, "3"),
    )
    (state,) = awards(book)
    assert (state.lapsed, state.vested, state.withheld, state.delivered) == (2, 8, 3, 0)
    assert not inventory(book).lots and book.balance("units", x.security) is None
    assert state.restriction == "restricted" and state.tax_point is None
    assert all(e.evidence for e in state.events)


def test_mirror_quarantined(db, ledger):
    x = ledger
    batch = x.admit(x.mirror, ALLOCATION, DELIVERY)
    assert {r.reason for r in batch.quarantines} == {"excluded_account"}
    assert not x.book(post(db, batch, batch.revision), scope=(x.mirror,)).events


@pytest.mark.parametrize(
    "extra",
    [
        award("delivery", 6, "1"),
        award("lapse", 6, "1"),
        award("withholding", 6, "1"),
        award("vest", 6, "1"),
        award("release", 6, "4", restriction="cleared"),
        award("clearance", 6, restriction="cleared"),
    ],
)
def test_bad_award_evidence_rolls_back(db, ledger, extra):
    x = ledger
    batch = x.admit(x.plan, ALLOCATION, VEST, DELIVERY, extra)
    with pytest.raises(ValueError):
        post(db, batch, batch.revision)
    assert not x.book(batch.revision + 1).events


@pytest.mark.parametrize(
    "defect",
    ["size", "direction", "reference", "currency", "endpoint", "date", "component"],
)
def test_unmatched_or_partial_cash_legs_block_not_external(ledger, defect):
    from desk.transfers import match

    x = ledger
    x.record(x.plan, move(x.broker, "-20", 5, cash=True))
    incoming = move(
        uuid4() if defect == "endpoint" else x.plan,
        {"size": "10", "direction": "-20"}.get(defect, "20"),
        3 if defect == "date" else 8,
        cash=True,
        reference="other" if defect == "reference" else "move",
        component="other" if defect == "component" else None,
    )
    if defect == "currency":
        incoming["currency"] = "AUD"
    book = x.record(x.broker, incoming)
    assert not match(book) and len(book.gaps) == 2
    assert {g.reason for g in book.gaps} == {"transfer_unmatched"}
    assert all(
        book.balance(c, "USD") is None
        for c in ("settled", "transit", "external_capital")
    )


def test_partial_components_pair_only_exact_explicit_slices(ledger):
    from desk.transfers import match

    x = ledger
    x.record(
        x.plan,
        move(x.broker, "-10", 5, cash=True, component="1"),
        move(x.broker, "-10", 5, cash=True, component="2"),
    )
    book = x.record(x.broker, move(x.plan, "10", 5, cash=True, component="1"))
    (pair,) = match(book)
    assert pair.amount == 10 and pair.transit == 0 and pair.flow == 0
    assert len(book.gaps) == 1 and book.gaps[0].reason == "transfer_unmatched"


def test_same_day_parcel_conservation_and_connected_void(db, ledger):
    x = ledger
    x.record(x.broker, move(x.plan, "1", 6))
    book = x.record(
        x.plan,
        row("buy", "origin", 2, "3", "-9", fee="1", price="3"),
        move(x.broker, "-1", 6, parcel_ref="origin"),
    )
    inv = inventory(book)
    assert sorted(str(l.native_cost) for l in inv.lots) == [
        "3.333333333333333333",
        "6.666666666666666667",
    ]
    assert sum(l.basis_aud for l in inv.lots) == Decimal(10) and not inv.transit
    incoming = next(e for e in book.events if e.account_id == x.broker)
    rev = void(db, incoming.id, "correct pair", book.cut.known_revision)
    current = x.book(rev)
    assert not any(e.data.kind == "transfer" for e in current.events)
    assert inventory(current).lots[0].units == 3
    assert x.book(book.cut.known_revision).digest == book.digest


def test_transfer_does_not_repeat_original_consideration_or_fee(ledger):
    x = ledger
    x.record(
        x.plan,
        row("buy", "origin", 2, "3", "-9", fee="1", price="3"),
        move(x.broker, "-2", 5, parcel_ref="origin"),
    )
    book = x.record(
        x.broker,
        move(x.plan, "2", 8),
        row("sell", "sold", 10, "-1", "4", price="4", fee="0", parcel_ref="move"),
    )
    inv = inventory(book)
    assert [l.fee for l in inv.lots if l.fee is not None] == [1]
    assert [l.consideration for l in inv.lots if l.consideration is not None] == [9]
    assert sum(l.native_cost for l in inv.lots) + inv.sales[0].native_cost == 10
    assert inv.sales[0].lineage == tuple(e.logical_id for e in book.events)


def test_overlapping_export_corroborates_delivery_fee_and_transfer(
    ledger, award_transfer_case
):
    x, r = ledger, award_transfer_case
    book = x.record(
        x.plan,
        DELIVERY,
        row("fee", "charge", 5, gross="-1", currency="USD"),
        move(x.broker, "-4", 5, parcel_ref="deliverya3"),
    )
    assert len(book.events) == len(r.after.events)
    assert (
        book.balance("units", x.security) == 10 and book.balance("expense", "USD") == 1
    )
    assert sum(len(e.evidence) == 2 for e in book.events) == 3
    assert inventory(book) == r.inv


def test_unit_mismatch_no_partial_allocation_or_duplicate_wealth(ledger):
    from desk.transfers import match

    x = ledger
    x.record(
        x.plan, ALLOCATION, DELIVERY, move(x.broker, "-4", 5, parcel_ref="deliverya3")
    )
    book = x.record(x.broker, move(x.plan, "2", 8))
    assert not match(book) and len(book.gaps) == 2
    assert book.balance("units", x.security) == 10 and not inventory(book).transit
    (lot,) = inventory(book).lots
    assert lot.account_id == x.plan and lot.units == 10


@pytest.mark.parametrize("parcel,amount", [("wrong", "4"), ("deliverya3", "11")])
def test_invalid_source_parcel_cannot_fund_broker(db, ledger, parcel, amount):
    x = ledger
    before = x.record(
        x.plan, ALLOCATION, DELIVERY, move(x.broker, "-" + amount, 5, parcel_ref=parcel)
    )
    batch = x.admit(x.broker, move(x.plan, amount, 8))
    with pytest.raises(ValueError, match="reference|allocation"):
        post(db, batch, batch.revision)
    assert x.book(batch.revision).events == before.events


def test_reject_second_delivery_of_same_tranche_at_broker(ledger, award_transfer_case):
    with pytest.raises(ValueError, match="conflicting award"):
        ledger.record(ledger.broker, DELIVERY)


def test_memo_units_do_not_inflate_splits(ledger):
    x = ledger
    split = row("split", "split", 9, numerator="2", denominator="1") | {
        "instrument_ref": "XASX:SYN"
    }
    book = x.record(x.plan, ALLOCATION, VEST, DELIVERY, split)
    (lot,) = inventory(book).lots
    assert (
        lot.units == book.balance("units", x.security) == 20 and lot.native_cost == 120
    )
    assert lot.restriction == "restricted"
