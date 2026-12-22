import csv
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from desk.db import Cut
from desk.imports import HEADER, ImportScope, approve, preview
from desk.journal import post, replace_opening, replay
from desk.lots import inventory
from desk.reconcile import Resolution, reconcile, resolve_gap
from desk.scope import (
    Account,
    AliasAssignment,
    Instrument,
    Interval,
    Mandate,
    MandateDraft,
    Ownership,
    onboard,
    scope_at,
)

T = "2024-07-01T04:00:00Z"
EARLY = "2024-06-28T04:00:00Z"
DEPOSIT = {"kind": "deposit", "gross": "100", "external_id": "funds"}
OPEN = {
    "kind": "opening_units",
    "quantity": "2",
    "instrument_ref": "XNYS:SYN",
    "currency": "",
}
BUY = {
    "kind": "buy",
    "external_id": "F1",
    "effective_date": "2024-06-30",
    "settlement_date": "2024-07-02",
    "instrument_ref": "XNYS:SYN",
    "quantity": "2",
    "gross": "-80",
    "fee": "1",
    "details_json": '{"price":"40","executed_at":"2024-06-30T15:30:00-04:00"}',
}
SETTLE = {
    "kind": "settlement",
    "effective_date": "2024-07-02",
    "gross": "-81",
    "details_json": '{"execution_ref":"F1"}',
}


def control(amount, dimension="cash", basis="trade_date", cut=T, **extra):
    details = {
        "dimension": dimension,
        "basis": basis,
        "precision": 2,
        "cut": cut,
    } | extra
    fields = (
        {"gross": amount}
        if dimension == "cash"
        else {"quantity": amount, "instrument_ref": "XNYS:SYN", "currency": ""}
    )
    return fields | {
        "kind": "control",
        "external_id": str(uuid4()),
        "effective_date": "2024-06-27" if cut == EARLY else "2024-06-30",
        "details_json": json.dumps(details),
    }


@pytest.fixture
def ledger(db, tmp_path, monkeypatch, request):
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(tmp_path / "blobs"))
    period = getattr(
        request, "param", Interval(start=date(2024, 6, 1), end=date(2024, 8, 1))
    )
    ids = {name: uuid4() for name in "ABC"}
    accounts = tuple(
        Account(
            id=key,
            provider="synthetic",
            entity="fixture",
            product="fixture",
            private_key=uuid4(),
            masked_label=name,
            mode="real",
            kind="native",
            coverage=period,
            exclusion_reason=None,
            ownership=Ownership(
                status="verified_sole", effective=period, evidence_id=uuid4(), share="1"
            ),
        )
        for name, key in ids.items()
    )
    securities = {
        symbol: Instrument(
            id=uuid4(),
            issuer_id=uuid4(),
            security_class="ordinary",
            kind="equity",
            quote_currency="USD",
            quote_unit="share",
            multiplier="1",
        )
        for symbol in ("SYN", "BETA", "GAMMA")
    }
    owner = uuid4()
    onboard(
        db,
        MandateDraft(
            owner_id=owner,
            expected_revision=0,
            effective=period,
            accounts=accounts,
            restrictions=(),
            instruments=tuple(securities.values()),
            mandate=Mandate(
                residency="unknown",
                income_definition="unknown",
                source_validity_days=None,
                review_minutes=None,
                monthly_target_aud=None,
                monthly_ceiling_aud=None,
            ),
            aliases=tuple(
                AliasAssignment(
                    id=uuid4(),
                    namespace="ticker",
                    venue="XNYS",
                    value=symbol,
                    instrument_id=security.id,
                    effective=period,
                )
                for symbol, security in securities.items()
            ),
        ),
    )

    def admit(
        name,
        *rows,
        basis="trade_date",
        original=True,
        stage="post",
        period=period,
        zone="America/New_York",
    ):
        source = str(uuid4())
        statement = tmp_path / "statement.txt"
        if isinstance(original, bytes):
            statement.write_bytes(original)
        else:
            statement.write_text(f"Synthetic statement {source}\n" + json.dumps(rows))
        scope = ImportScope(
            owner_id=owner,
            account_id=ids[name],
            source_ref=source,
            period=period,
            basis=basis,
            zone=zone,
            issued=period.end,
            observed=datetime.combine(period.end, datetime.min.time(), UTC),
            rights="synthetic",
            retain_until=None,
            parser_version="canonical/1",
            mapping_version="reviewed/1",
            original=statement if original else None,
        )
        path = tmp_path / "fixture.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, HEADER.split(","))
            writer.writeheader()
            for i, row in enumerate(rows, 2):
                writer.writerow(
                    {
                        "account_ref": str(ids[name]),
                        "source_ref": source,
                        "locator": f"page:1/item:{i}" if original else f"line:{i}",
                        "group_ref": f"group-{i}",
                        "effective_date": "2024-06-20",
                        "currency": "USD",
                        "details_json": "{}",
                    }
                    | row
                )
        p = preview(db, path, scope)
        if stage == "preview":
            return p
        batch = approve(db, p.id, p.revision)
        if stage == "post":
            assert not batch.quarantines
            post(db, batch, batch.revision)
        return batch

    def cut(names="A", instant=T):
        return Cut(
            as_of=datetime.fromisoformat(instant),
            scope=tuple(ids[n] for n in names),
            known_revision=db.execute("SELECT revision FROM owner").fetchone()[0],
        )

    return SimpleNamespace(
        admit=admit, cut=cut, ids=ids, owner=owner, securities=securities
    )


@pytest.fixture
def boundary_case(db, ledger):
    ledger.admit("A", DEPOSIT, OPEN, BUY, SETTLE)
    ledger.admit("A", control("19"), control("4", "units"))
    ledger.admit("B", DEPOSIT, control("100.01"))
    ledger.admit("C", DEPOSIT, control("100", cut=EARLY))

    cut = ledger.cut("ABC")
    before = replay(db, cut)
    fill = next(e for e in before.events if e.data.kind == "buy")
    assert fill.instant.astimezone(ZoneInfo("Australia/Sydney")).date() == date(
        2024, 7, 1
    )
    assert before.pending == (fill.logical_id,)
    result = reconcile(db, cut)
    assert "bridge_missing" in {c.reason for c in result.checks}
    labels = {v: k for k, v in ledger.ids.items()}
    (difference,) = [c for c in result.checks if c.reason == "difference"]
    assert difference.commodity == "USD"
    return SimpleNamespace(
        verified_accounts={labels[i] for i in result.verified_accounts},
        excluded={labels[i] for i in result.excluded},
        unexplained_usd=str(difference.delta),
        basis_verified=next(
            s for s in result.statuses if s.account_id == ledger.ids["A"]
        ).basis
        == "verified",
        no_plugs=replay(db, ledger.cut("ABC")) == before and len(before.events) == 5,
    )


def test_boundary(boundary_case):
    r = boundary_case
    assert r.verified_accounts == {"A"} and r.excluded == {"B", "C"}
    assert r.unexplained_usd == "0.01" and not r.basis_verified and r.no_plugs


@pytest.mark.parametrize(
    ("rounding", "statement", "residual", "accepted"),
    [
        (None, "100.00", "-0.005", False),
        ("half_even", "100.00", "-0.005", True),
        ("half_up", "100.01", "0.005", True),
        ("half_even", "100.01", "0.005", False),
    ],
)
def test_round_once_after_sum(db, ledger, rounding, statement, residual, accepted):
    ledger.admit(
        "A",
        DEPOSIT | {"gross": "50.003"},
        DEPOSIT | {"gross": "50.002", "external_id": "second"},
        control(statement, rounding=rounding),
    )
    result = reconcile(db, ledger.cut())
    (check,) = result.checks
    assert (check.expected, check.actual, check.delta) == (
        Decimal("100.005"),
        Decimal(statement),
        Decimal(residual),
    )
    assert check.rounding == rounding and check.precision == 2
    assert bool(result.verified_accounts) == accepted


def test_union_missing_controls_and_ledger_are_not_zero(db, ledger):
    ledger.admit("A", DEPOSIT, control("0") | {"currency": "AUD"})
    result = reconcile(db, ledger.cut())
    assert {(c.commodity, c.reason, c.expected, c.actual) for c in result.checks} == {
        ("USD", "missing_control", None, None),
        ("AUD", "missing_ledger", None, Decimal(0)),
    }
    assert result.coverage == "unavailable" and not result.verified_accounts
    assert reconcile(db, ledger.cut("")).coverage == "unavailable"


@pytest.mark.parametrize("exhaustive", [True, False])
def test_exhaustive_statement_only_implies_omitted_zero(db, ledger, exhaustive):
    ledger.admit("A", {"kind": "opening_cash", "gross": "0", "currency": "AUD"})
    ledger.admit("A", DEPOSIT, control("100", exhaustive=exhaustive))
    result = reconcile(db, ledger.cut())
    aud = next(c for c in result.checks if c.commodity == "AUD")
    assert (
        aud.implied_zero == exhaustive and bool(result.verified_accounts) == exhaustive
    )
    assert aud.actual == (Decimal(0) if exhaustive else None)
    (status,) = result.statuses
    assert status.quantity == "unavailable" and status.award == "unavailable"
    assert status.availability == status.valuation == "unavailable"


def decision(ledger, action, **kwargs):
    return Resolution(
        owner_id=ledger.owner,
        account_id=ledger.ids["A"],
        action=action,
        reason="reviewed synthetic evidence",
        expected_revision=ledger.cut().known_revision,
        **(
            {
                "starts_at": datetime.fromisoformat(T),
                "ends_at": datetime.fromisoformat(T),
            }
            | kwargs
        ),
    )


def test_earlier_control_needs_reviewed_stream_coverage_to_t(db, ledger):
    old = ledger.admit("A", DEPOSIT, control("100", cut=EARLY))
    movement = ledger.admit(
        "A",
        DEPOSIT | {"effective_date": "2024-06-29", "gross": "1", "external_id": "flow"},
    )
    other = ledger.admit("B", DEPOSIT)
    args = {
        "control_id": old.controls[0].id,
        "starts_at": datetime.fromisoformat(EARLY),
    }

    def bridge(batch, **extra):
        return decision(
            ledger,
            "add_evidence",
            complete=True,
            evidence_id=batch.groups[0].rows[0].id,
            **(args | extra),
        )

    for invalid in (
        bridge(old),
        bridge(other),
        bridge(movement, starts_at=datetime.fromisoformat("2024-06-29T00:00:00Z")),
    ):
        with pytest.raises(ValueError):
            resolve_gap(db, invalid)
    resolve_gap(
        db, bridge(movement, ends_at=datetime.fromisoformat("2024-06-30T04:00:00Z"))
    )
    prior = ledger.cut()
    resolve_gap(db, bridge(movement))
    assert reconcile(db, prior).checks[0].reason == "bridge_missing"
    result = reconcile(db, ledger.cut())
    (c,) = result.checks
    assert result.verified_accounts == (ledger.ids["A"],)
    assert (c.expected, c.actual, c.projected) == (
        Decimal(100),
        Decimal(100),
        Decimal(101),
    )
    assert c.coverage_id == result.decisions[-1].id
    assert not reconcile(
        db, ledger.cut(instant="2024-07-01T04:00:01Z")
    ).verified_accounts
    ledger.admit("A", control("101.01"))
    assert reconcile(db, ledger.cut()).checks[0].reason == "difference"


def test_ties_correction_exclusion_and_stale_preview(db, ledger):
    from psycopg.errors import CheckViolation

    first = ledger.admit("A", DEPOSIT, control("100.01"))
    stale = ledger.admit("A", control("100"), stage="preview")
    ack = decision(ledger, "acknowledge")
    resolve_gap(db, ack)
    with pytest.raises(ValueError, match="stale"):
        approve(db, stale.id, stale.revision)
    assert reconcile(db, ledger.cut()).checks[0].reason == "difference"
    second = ledger.admit("A", control("100"))
    tie = ledger.cut()
    assert {c.reason for c in reconcile(db, tie).checks} == {"conflict"}
    args = {"control_id": first.controls[0].id, "evidence_id": second.controls[0].id}
    correction = decision(ledger, "correct", **args)
    resolve_gap(db, correction)
    with pytest.raises(ValueError, match="stale"):
        resolve_gap(db, correction)
    with pytest.raises(ValueError, match="superseded"):
        resolve_gap(db, decision(ledger, "correct", **args))
    ledger.admit("A", control("100"))
    before = ledger.cut()
    checks = reconcile(db, before).checks
    assert len(checks) == 2 and all(c.reason is None for c in checks)
    resolve_gap(db, decision(ledger, "exclude"))
    assert "owner_excluded" in reconcile(db, ledger.cut()).statuses[0].reasons
    assert reconcile(db, before).verified_accounts == (ledger.ids["A"],)
    assert not reconcile(db, tie).verified_accounts
    with pytest.raises(CheckViolation, match="immutable"), db.transaction():
        db.execute("DELETE FROM gap_resolution")


def test_verified_opening_replaced_without_stacking_or_inventing_history(db, ledger):
    ledger.admit(
        "A", {"kind": "opening_cash", "gross": "100", "effective_date": "2024-06-21"}
    )
    assert not reconcile(db, ledger.cut()).verified_accounts
    ledger.admit("A", control("100"))
    prior = ledger.cut()
    (seed,) = replay(db, prior).events
    history = ledger.admit("A", DEPOSIT, stage="approve")
    replace_opening(db, history, seed.id, "reviewed history", history.revision)
    for cut in (prior, ledger.cut()):
        result = reconcile(db, cut)
        assert result.checks[0].expected == Decimal(100)
        assert result.verified_accounts == (ledger.ids["A"],)
        assert result.statuses[0].history == "incomplete"
        assert "history_unproven" in result.statuses[0].reasons
    assert replay(db, ledger.cut()).events[0].data.kind == "deposit"


def test_unposted_control_and_standalone_csv_cannot_verify(db, ledger):
    ledger.admit("A", DEPOSIT)
    batch = ledger.admit("A", control("100"), original=False, stage="approve")
    assert reconcile(db, ledger.cut()).checks[0].reason == "missing_control"
    post(db, batch, batch.revision)
    assert reconcile(db, ledger.cut()).checks[0].reason == "independence_missing"


def test_documented_local_day_end_is_exclusive(db, ledger):
    ledger.admit("A", DEPOSIT, control("100", cut=None, reference="local_day_end"))
    assert reconcile(db, ledger.cut()).verified_accounts
    ledger.admit(
        "A",
        BUY
        | {
            "effective_date": "2024-07-01",
            "details_json": '{"price":"40","executed_at":"2024-07-01T00:00:00-04:00"}',
        },
    )
    c = next(c for c in reconcile(db, ledger.cut()).checks if c.dimension == "cash")
    assert c.statement_at == datetime.fromisoformat(T)
    assert c.reason == "cut_ambiguous" and c.expected == Decimal(100)
    ledger.admit("B", DEPOSIT, control("100", cut=None))
    assert reconcile(db, ledger.cut("B")).checks[0].reason == "cut_unknown"


@pytest.mark.parametrize(
    ("fill", "pending_units", "pending_cash"),
    [
        (BUY, "2", "-81"),
        (BUY | {"kind": "sell", "quantity": "-2", "gross": "80"}, "-2", "79"),
    ],
)
def test_pending_signed_units_cash_and_direct_availability(
    db, ledger, fill, pending_units, pending_cash
):
    ledger.admit("A", DEPOSIT, OPEN, fill)
    ledger.admit(
        "A",
        control("100", basis="settled"),
        control("2", "units", "settled"),
        basis="settled",
    )
    result = reconcile(db, ledger.cut())
    assert not result.verified_accounts
    assert {
        c.dimension
        for c in result.checks
        if c.reason == "missing_control" and c.basis == "pending"
    } == {"units", "cash"}
    ledger.admit(
        "A",
        control(pending_cash, basis="pending"),
        control(pending_units, "units", "pending"),
        basis="pending",
    )
    ledger.admit("A", control("10", basis="available"), basis="available")
    result = reconcile(db, ledger.cut())
    assert result.verified_accounts == (ledger.ids["A"],)
    assert result.statuses[0].availability == "observed"
    c = next(c for c in result.checks if c.basis == "available")
    assert c.actual == Decimal(10) and c.expected is c.projected is None


@pytest.mark.parametrize(
    ("due", "reason"),
    [("", "settlement_unknown"), ("2024-06-30", "settlement_overdue")],
)
def test_missing_settlement_blocks_matching_trade_controls(db, ledger, due, reason):
    ledger.admit(
        "A",
        DEPOSIT,
        BUY | {"settlement_date": due},
        control("19"),
        control("2", "units"),
    )
    result = reconcile(db, ledger.cut())
    assert not result.verified_accounts and reason in result.statuses[0].reasons


def award(action, day, amount, tranche="a", **details):
    return OPEN | {
        "kind": "award",
        "external_id": f"{action}-{tranche}",
        "effective_date": f"2024-06-{day:02d}",
        "quantity": amount,
        "details_json": json.dumps(
            {"plan": "p", "grant": "g", "tranche": tranche, "action": action, **details}
        ),
    }


def test_award_only_is_memo_and_measure_must_be_explicit(db, ledger):
    allocation = award("allocation", 10, "10")
    outstanding = control(
        "10", "award", tranche="a", component="outstanding_undelivered"
    )
    ledger.admit("A", allocation, outstanding)
    result = reconcile(db, ledger.cut())
    assert result.coverage == "unavailable" and result.statuses[0].award == "verified"


def test_ambiguous_award_measure(db, ledger):
    ledger.admit(
        "B", award("allocation", 10, "10"), control("10", "award", tranche="a")
    )
    assert reconcile(db, ledger.cut("B")).checks[0].reason == "measure_unknown"


def test_award_without_double_subtraction(db, ledger):
    ledger.admit(
        "C",
        award("allocation", 10, "10"),
        award("vest", 11, "9"),
        award("withholding", 12, "1"),
        award("delivery", 13, "6"),
        award("lapse", 14, "1"),
        control("2", "award", tranche="a", component="outstanding_undelivered"),
        control("6", "units"),
    )
    result = reconcile(db, ledger.cut("C"))
    assert result.verified_accounts == (ledger.ids["C"],)
    assert {(c.dimension, c.expected) for c in result.checks} == {
        ("units", Decimal(6)),
        ("award", Decimal(2)),
    }


def test_void_invalidates_reviewed_bridge(db, ledger):
    from desk.journal import void

    old = ledger.admit("A", DEPOSIT, control("100", cut=EARLY))
    move = ledger.admit(
        "A", DEPOSIT | {"effective_date": "2024-06-29", "external_id": "later"}
    )
    bridge = decision(
        ledger,
        "add_evidence",
        complete=True,
        control_id=old.controls[0].id,
        starts_at=datetime.fromisoformat(EARLY),
        evidence_id=move.groups[0].rows[0].id,
    )
    resolve_gap(db, bridge)
    prior = ledger.cut()
    void(db, replay(db, prior).events[-1].id, "reviewed void", prior.known_revision)
    assert reconcile(db, prior).verified_accounts
    assert reconcile(db, ledger.cut()).checks[0].reason == "bridge_missing"
    with pytest.raises(ValueError):
        resolve_gap(
            db,
            bridge.model_copy(
                update={"expected_revision": ledger.cut().known_revision}
            ),
        )


def test_unrelated_future_row_cannot_supply_bridge(db, ledger):
    old = ledger.admit("A", DEPOSIT, control("100", cut=EARLY))
    move = ledger.admit(
        "A", DEPOSIT | {"effective_date": "2024-07-05", "external_id": "later"}
    )
    with pytest.raises(ValueError):
        resolve_gap(
            db,
            decision(
                ledger,
                "add_evidence",
                complete=True,
                control_id=old.controls[0].id,
                starts_at=datetime.fromisoformat(EARLY),
                evidence_id=move.groups[0].rows[0].id,
            ),
        )


def test_quarantined_rows_and_unavailable_original_block_verification(db, ledger):
    valid = ledger.admit("A", DEPOSIT, control("100"))
    held = ledger.admit("A", {"kind": "unsupported"}, stage="approve")
    post(db, held, held.revision)
    (status,) = reconcile(db, ledger.cut()).statuses
    assert "quarantine" in status.reasons and not status.eligible
    db.execute(
        "UPDATE blob SET unavailable_at=clock_timestamp() WHERE digest=%s",
        (valid.original_digest,),
    )
    result = reconcile(db, ledger.cut())
    assert result.checks[0].reason == "evidence_unavailable"


def test_basis_mismatch_and_future_statements_never_verify(db, ledger):
    ledger.admit("A", DEPOSIT, control("100", basis="settled"))
    assert reconcile(db, ledger.cut()).checks[0].reason == "basis_mismatch"
    ledger.admit("B", DEPOSIT, control("100"))
    assert reconcile(db, ledger.cut("B", EARLY)).checks[0].reason == "missing_control"


def test_bridge_needs_explicit_completeness_and_full_original_interval(db, ledger):
    old = ledger.admit("A", DEPOSIT, control("100", cut=EARLY))
    stale = ledger.admit("A", control("100", cut=EARLY))
    partial = ledger.admit(
        "A",
        DEPOSIT | {"effective_date": "2024-06-29", "external_id": "flow"},
        period=Interval(start=date(2024, 6, 29), end=date(2024, 7, 2)),
    )
    args = {
        "starts_at": datetime.fromisoformat(EARLY),
        "control_id": old.controls[0].id,
        "evidence_id": partial.groups[0].rows[0].id,
    }
    with pytest.raises(ValueError, match="completeness"):
        resolve_gap(db, decision(ledger, "add_evidence", **args))
    with pytest.raises(ValueError, match="interval"):
        resolve_gap(db, decision(ledger, "add_evidence", complete=True, **args))
    args["evidence_id"] = stale.controls[0].id
    with pytest.raises(ValueError, match="movement"):
        resolve_gap(db, decision(ledger, "add_evidence", complete=True, **args))
    assert not reconcile(db, ledger.cut()).verified_accounts


@pytest.mark.parametrize("remove", [True, False])
def test_active_evidence_is_rechecked_between_runs(db, ledger, tmp_path, remove):
    batch = ledger.admit("A", DEPOSIT)
    ledger.admit("A", control("100"))
    cut = ledger.cut()
    assert reconcile(db, cut).verified_accounts
    original = tmp_path / "blobs" / batch.original_digest
    if remove:
        original.unlink()
    else:
        original.write_bytes(b"changed")
    result = reconcile(db, cut)
    assert (
        not result.verified_accounts
        and "evidence_unavailable" in result.statuses[0].reasons
    )


def test_seed_csv_repackaged_as_original_is_not_independent(db, ledger, tmp_path):
    seed = ledger.admit("A", {"kind": "opening_cash", "gross": "100"}, original=False)
    seed_csv = (tmp_path / "blobs" / seed.digest).read_bytes()
    ledger.admit("A", control("100"), original=seed_csv)
    result = reconcile(db, ledger.cut())
    assert (
        not result.verified_accounts
        and result.checks[0].reason == "independence_missing"
    )


def test_unmatched_and_dependent_transfer_do_not_verify(db, ledger):
    def leg(other, gross):
        return {
            "kind": "transfer",
            "gross": gross,
            "external_id": "pair",
            "effective_date": "2024-06-22",
            "details_json": json.dumps(
                {"counterparty_ref": str(ledger.ids[other]), "reference": "pair"}
            ),
        }

    ledger.admit("A", {"kind": "opening_cash", "gross": "100"})
    ledger.admit("A", leg("B", "-20"), control("80"))
    status = reconcile(db, ledger.cut()).statuses[0]
    assert not status.eligible and "transfer_unmatched" in status.reasons
    ledger.admit("B", leg("A", "20"), control("20.01"))
    result = reconcile(db, ledger.cut("AB"))
    assert not result.verified_accounts
    source = next(s for s in result.statuses if s.account_id == ledger.ids["A"])
    assert source.cash == "verified" and "transfer_dependency" in source.reasons
    assert source.reasons == ("history_unproven", "transfer_dependency")
    assert reconcile(db, ledger.cut("BA")).statuses == result.statuses


def transfer(ledger, other, amount, *, cash=False, day=22, **details):
    fields = {"gross": amount} if cash else OPEN | {"quantity": amount}
    return fields | {
        "kind": "transfer",
        "external_id": "move",
        "effective_date": f"2024-06-{day:02d}",
        "details_json": json.dumps(
            {"counterparty_ref": str(ledger.ids[other]), "reference": "move", **details}
        ),
    }


@pytest.mark.parametrize("loss", ["tombstone", "corrupt"])
def test_transferred_parcel_requires_out_of_scope_origin_evidence(
    db, ledger, tmp_path, loss
):
    origin = ledger.admit(
        "A",
        OPEN
        | {
            "external_id": "lot",
            "details_json": '{"basis_aud":"80","acquired":"2024-06-01"}',
        },
    )

    ledger.admit("A", transfer(ledger, "B", "-2", parcel_ref="lot"))
    ledger.admit("B", transfer(ledger, "A", "2"), control("2", "units"))
    ledger.admit("C", DEPOSIT, control("100"))
    cut = ledger.cut("B")
    (before,) = reconcile(db, cut).statuses
    assert before.eligible and before.basis == "verified"
    if loss == "tombstone":
        db.execute(
            "UPDATE blob SET unavailable_at=clock_timestamp() WHERE digest=%s",
            (origin.original_digest,),
        )
    else:
        (tmp_path / "blobs" / origin.digest).write_bytes(b"changed")
    (after,) = reconcile(db, cut).statuses
    assert not after.eligible and after.basis == "incomplete"
    assert "evidence_unavailable" in after.reasons
    assert reconcile(db, ledger.cut("BC")).verified_accounts == (ledger.ids["C"],)


def test_settlement_moves_compartments_but_not_net_cash(db, ledger):
    ledger.admit("A", DEPOSIT, BUY, SETTLE)
    after = "2024-07-03T04:00:00Z"
    ledger.admit(
        "A",
        control("19", basis="settled", cut=after) | {"effective_date": "2024-07-02"},
        control("2", "units", "settled", after) | {"effective_date": "2024-07-02"},
        basis="settled",
    )
    result = reconcile(db, ledger.cut(instant=after))
    assert result.verified_accounts
    assert {(c.dimension, c.expected) for c in result.checks} == {
        ("cash", Decimal(19)),
        ("units", Decimal(2)),
    }


@pytest.mark.parametrize("separate", [True, False])
@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ({"kind": "opening_cash", "gross": "100"}, control("100")),
        (OPEN, control("2", "units")),
    ],
)
def test_opening_cannot_prove_itself_from_same_original(
    db, ledger, separate, opening, closing
):
    if separate:
        original = b"synthetic statement with two rows"
        ledger.admit("A", opening, original=original)
        ledger.admit("A", closing | {"locator": "page:1/item:3"}, original=original)
    else:
        ledger.admit("A", opening, closing)
    result = reconcile(db, ledger.cut())
    assert not result.verified_accounts
    assert result.checks[0].reason == "independence_missing"


def test_exhaustive_control_cannot_prove_its_own_omitted_opening(db, ledger):
    ledger.admit(
        "A",
        DEPOSIT,
        {"kind": "opening_cash", "currency": "AUD", "gross": "0"},
        control("100", exhaustive=True),
    )
    result = reconcile(db, ledger.cut())
    assert {(c.commodity, c.reason) for c in result.checks} == {
        ("AUD", "independence_missing"),
        ("USD", None),
    }


def test_mixed_exhaustiveness_blocks_omitted_zero(db, ledger):
    ledger.admit("A", {"kind": "opening_cash", "currency": "AUD", "gross": "0"})
    ledger.admit(
        "A",
        DEPOSIT,
        control("100", exhaustive=True),
        control("100", exhaustive=False),
    )
    result = reconcile(db, ledger.cut())
    assert not result.verified_accounts and "conflict" in result.statuses[0].reasons
    omitted = next(c for c in result.checks if c.commodity == "AUD")
    assert omitted.reason == "missing_control" and not omitted.implied_zero


@pytest.mark.parametrize(
    "other", [control("100"), control("100", basis="settled", exhaustive=True)]
)
def test_every_row_must_attest_valid_exhaustive_coverage(db, ledger, other):
    ledger.admit("A", {"kind": "opening_cash", "currency": "AUD", "gross": "0"})
    ledger.admit("A", DEPOSIT, other, control("100", exhaustive=True))
    result = reconcile(db, ledger.cut())
    omitted = next(c for c in result.checks if c.commodity == "AUD")
    assert omitted.reason == "missing_control" and not omitted.implied_zero
    assert omitted.actual is None and not result.verified_accounts


@pytest.mark.parametrize(
    ("invalid", "document_basis", "reason"),
    [
        (control("90", cut=None), "trade_date", "cut_unknown"),
        (control("90", basis="settled"), "trade_date", "basis_mismatch"),
        (control("90"), "settled", "basis_mismatch"),
    ],
)
def test_invalid_control_can_be_corrected_at_original_measurement(
    db, ledger, invalid, document_basis, reason
):
    old = ledger.admit("A", DEPOSIT, invalid, basis=document_basis)
    before = ledger.cut()
    assert reconcile(db, before).checks[0].reason == reason
    new = ledger.admit("A", control("100"))
    wrong_date = ledger.admit("A", control("100", cut=EARLY))
    args = {"control_id": old.controls[0].id, "evidence_id": new.controls[0].id}
    early = datetime.fromisoformat(EARLY)
    for candidate in (args, args | {"evidence_id": wrong_date.controls[0].id}):
        with pytest.raises(ValueError):
            resolve_gap(
                db,
                decision(
                    ledger, "correct", starts_at=early, ends_at=early, **candidate
                ),
            )
    assert not reconcile(db, ledger.cut()).verified_accounts
    resolve_gap(db, decision(ledger, "correct", **args))
    result = reconcile(db, ledger.cut())
    assert result.verified_accounts and len(result.checks) == 1
    assert result.checks[0].control_id == args["evidence_id"]
    assert reconcile(db, before).checks[0].reason == reason


@pytest.mark.parametrize("detail_basis", ["settled", "trade_date"])
def test_correction_rejects_unstated_basis(db, ledger, detail_basis):
    old = ledger.admit("A", control("100", basis=detail_basis))
    new = ledger.admit("A", control("0", basis="pending"), basis="pending")
    with pytest.raises(ValueError, match="basis"):
        resolve_gap(
            db,
            decision(
                ledger,
                "correct",
                control_id=old.controls[0].id,
                evidence_id=new.controls[0].id,
            ),
        )


@pytest.mark.parametrize(
    "ledger", [Interval(start=date(2024, 11, 1), end=date(2024, 11, 5))], indirect=True
)
def test_ambiguous_day_end_correction_requires_explicit_local_midnight(db, ledger):
    zone = "America/Havana"  # Midnight repeats on 3 November.
    day = {"effective_date": "2024-11-02"}
    old = ledger.admit(
        "A", control("100", cut=None, reference="local_day_end") | day, zone=zone
    )
    midnight = "2024-11-03T00:00:00-05:00"
    assert reconcile(db, ledger.cut(instant=midnight)).checks[0].reason == "cut_unknown"

    def correct(at):
        new = ledger.admit("A", control("100", cut=at) | day, zone=zone)
        instant = datetime.fromisoformat(at)
        return decision(
            ledger,
            "correct",
            control_id=old.controls[0].id,
            evidence_id=new.controls[0].id,
            starts_at=instant,
            ends_at=instant,
        )

    intraday = correct("2024-11-02T00:01:00-04:00")
    with pytest.raises(ValueError, match="measurement"):
        resolve_gap(db, intraday)
    corrected = correct(midnight)
    resolve_gap(db, corrected)
    (check,) = reconcile(db, ledger.cut(instant=midnight)).checks
    assert check.control_id == corrected.evidence_id


def test_unknown_control_does_not_poison_later_statement_days(db, ledger):
    ledger.admit(
        "A", DEPOSIT, control("90", cut=None) | {"effective_date": "2024-06-27"}
    )
    ledger.admit("A", control("100"))
    assert reconcile(db, ledger.cut(instant=EARLY)).checks[0].reason == "cut_unknown"
    assert reconcile(db, ledger.cut()).verified_accounts


@pytest.mark.parametrize("action", ["exclude", "acknowledge"])
def test_gap_resolution_rejects_unknown_scope_atomically(db, ledger, action):
    before = ledger.cut()
    invalid = decision(ledger, action).model_copy(update={"account_id": uuid4()})
    with pytest.raises(ValueError, match="invalid resolution scope"):
        resolve_gap(db, invalid)
    assert before == ledger.cut() and not reconcile(db, before).decisions


@pytest.mark.parametrize(
    ("zone", "at", "blocked"),
    [
        ("Australia/Sydney", "2024-06-30T22:00:00Z", True),
        ("America/New_York", "2024-07-01T02:00:00Z", False),
    ],
)
def test_quarantine_uses_document_local_date(db, ledger, zone, at, blocked):
    ledger.admit("A", DEPOSIT, control("100", cut=at))
    held = ledger.admit(
        "A",
        {"kind": "unsupported", "effective_date": "2024-07-01"},
        zone=zone,
        period=Interval(start=date(2024, 7, 1), end=date(2024, 8, 1)),
        stage="approve",
    )
    assert held.quarantines
    post(db, held, held.revision)
    status = reconcile(db, ledger.cut(instant=at)).statuses[0]
    assert bool(status.quarantines) == blocked and status.eligible != blocked


def test_half_open_bridge_covers_end_midnight_but_no_later(db, ledger):
    old = ledger.admit("A", DEPOSIT, control("100", cut=EARLY))
    move = ledger.admit(
        "A",
        DEPOSIT | {"effective_date": "2024-06-29", "external_id": "flow"},
        period=Interval(start=date(2024, 6, 1), end=date(2024, 7, 1)),
    )
    args = {
        "complete": True,
        "control_id": old.controls[0].id,
        "starts_at": datetime.fromisoformat(EARLY),
        "evidence_id": move.groups[0].rows[0].id,
    }
    with pytest.raises(ValueError, match="interval"):
        resolve_gap(
            db,
            decision(
                ledger,
                "add_evidence",
                ends_at=datetime.fromisoformat("2024-07-01T04:00:00.000001Z"),
                **args,
            ),
        )
    resolve_gap(db, decision(ledger, "add_evidence", **args))
    assert reconcile(db, ledger.cut()).verified_accounts
    ledger.admit(
        "A",
        BUY
        | {
            "effective_date": "2024-07-01",
            "details_json": '{"price":"40","executed_at":"2024-07-01T00:00:00-04:00"}',
        },
    )
    with pytest.raises(ValueError, match="interval"):
        resolve_gap(db, decision(ledger, "add_evidence", **args))


@pytest.mark.parametrize("reason", ["quarantine", "evidence_unavailable"])
def test_blocked_basis_cannot_be_verified(db, ledger, reason):
    seed = ledger.admit(
        "A", OPEN | {"details_json": '{"basis_aud":"80","acquired":"2024-06-01"}'}
    )
    ledger.admit("A", control("2", "units"))
    assert reconcile(db, ledger.cut()).statuses[0].basis == "verified"
    if reason == "quarantine":
        held = ledger.admit("A", {"kind": "unsupported"}, stage="approve")
        post(db, held, held.revision)
    else:
        db.execute(
            "UPDATE blob SET unavailable_at=clock_timestamp() WHERE digest=%s",
            (seed.original_digest,),
        )
    status = reconcile(db, ledger.cut()).statuses[0]
    assert reason in status.reasons and status.basis == "incomplete"


SELL = BUY | {"kind": "sell", "quantity": "-2", "gross": "80"}


@pytest.mark.parametrize(
    ("extra", "units", "net"),
    [
        ((), "0", "79"),
        (
            (
                BUY
                | {
                    "external_id": "F2",
                    "details_json": '{"price":"40","executed_at":"2024-06-30T15:40:00-04:00"}',
                },
            ),
            "2",
            "-2",
        ),
    ],
)
def test_pending_only_cash_verified_by_independent_exact_pair_not_an_opening(
    db, ledger, extra, units, net
):
    ledger.admit("A", OPEN, SELL, *extra)
    ledger.admit("A", control(units, "units"))
    ledger.admit("A", control("0", basis="settled"), basis="settled")
    ledger.admit("A", control(net, basis="pending"), basis="pending")
    cut = ledger.cut()
    book = replay(db, cut)
    result = reconcile(db, cut)
    assert result.verified_accounts and result.statuses[0].history != "verified"
    assert {
        (c.basis, c.expected, c.projected, c.reason)
        for c in result.checks
        if c.dimension == "cash"
    } == {
        ("settled", Decimal(0), Decimal(0), None),
        ("pending", Decimal(net), Decimal(net), None),
    }
    assert replay(db, cut) == book and book.balance("settled", "USD") is None


def test_explicit_zero_opening_supports_trade_date_with_independent_close(db, ledger):
    ledger.admit("A", {"kind": "opening_cash", "gross": "0"}, OPEN, SELL)
    ledger.admit("A", control("0", "units"), control("79"))
    result = reconcile(db, ledger.cut())
    assert result.verified_accounts and result.statuses[0].history == "incomplete"


@pytest.mark.parametrize(
    ("at", "execution"),
    [
        ("2024-05-31T23:00:00Z", "08:30:00"),
        ("2024-05-31T14:00:00Z", "00:00:00"),
    ],
)
def test_first_sydney_day_uses_local_mandate_and_coverage(db, ledger, at, execution):
    zone = "Australia/Sydney"
    day = {"effective_date": "2024-06-01"}
    ledger.admit(
        "A",
        BUY
        | day
        | {
            "details_json": json.dumps(
                {"price": "40", "executed_at": f"2024-06-01T{execution}+10:00"}
            )
        },
        control("2", "units", cut=at) | day,
        zone=zone,
    )
    for basis, amount in [("settled", "0"), ("pending", "-81")]:
        ledger.admit(
            "A", control(amount, basis=basis, cut=at) | day, basis=basis, zone=zone
        )
    result = reconcile(db, ledger.cut(instant=at))
    assert result.statuses[0].ownership == "included" and result.verified_accounts


def test_new_york_last_day_closes_at_exclusive_midnight(db, ledger):
    ledger.admit(
        "A",
        DEPOSIT,
        control("100", cut=None, reference="local_day_end")
        | {"effective_date": "2024-07-31"},
    )
    closing = reconcile(db, ledger.cut(instant="2024-08-01T04:00:00Z"))
    assert closing.statuses[0].ownership == "included" and closing.verified_accounts
    after = reconcile(db, ledger.cut(instant="2024-08-01T04:00:00.000001Z"))
    assert (
        after.statuses[0].ownership == "missing_scope" and not after.verified_accounts
    )


def test_zones_must_agree_on_account_coverage(db, ledger):
    at = "2024-07-31T23:00:00Z"
    ledger.admit("A", DEPOSIT, zone="Australia/Sydney")
    ledger.admit("A", control("100", cut=at) | {"effective_date": "2024-07-31"})
    ledger.admit(
        "B", DEPOSIT, control("100", cut=at) | {"effective_date": "2024-07-31"}
    )
    result = reconcile(db, ledger.cut("AB", at))
    assert result.verified_accounts == (ledger.ids["B"],)
    assert (
        next(s for s in result.statuses if s.account_id == ledger.ids["A"]).ownership
        != "included"
    )


def test_pending_pair_requires_account_coverage_at_cut(db, ledger):
    at = "2024-08-01T04:00:00Z"
    ledger.admit("A", OPEN, SELL | {"settlement_date": "2024-08-02"})
    for basis, amount in [("settled", "0"), ("pending", "79")]:
        ledger.admit(
            "A",
            control(amount, basis=basis, cut=at) | {"effective_date": "2024-07-31"},
            basis=basis,
        )
    prior = ledger.cut(instant=at)
    snapshot = scope_at(db, ledger.owner, date(2024, 7, 31), prior.known_revision)
    account = next(a for a in snapshot.accounts if a.id == ledger.ids["A"])
    onboard(
        db,
        MandateDraft(
            owner_id=ledger.owner,
            expected_revision=prior.known_revision,
            effective=snapshot.effective,
            mandate=snapshot.mandate,
            restrictions=(),
            accounts=(account.model_copy(update={"coverage": None}),),
        ),
    )
    result = reconcile(db, ledger.cut(instant=at))
    assert result.statuses[0].ownership == "missing_coverage"
    settled = next(c for c in result.checks if c.basis == "settled")
    assert settled.reason == "settled_unknown" and settled.projected is None
    covered = reconcile(db, prior)
    assert next(c for c in covered.checks if c.basis == "settled").projected == 0


@pytest.mark.parametrize(
    "case",
    [
        "pending_only",
        "trade_date_only",
        "settled_only",
        "rounded_zero",
        "nonzero",
        "pending_difference",
        "no_original",
        "missing_settlement",
        "overdue",
        "quarantine",
    ],
)
def test_pending_only_cash_does_not_imply_settled_zero(db, ledger, case):
    due = {"missing_settlement": "", "overdue": "2024-06-30"}.get(case, "2024-07-02")
    ledger.admit("A", OPEN, SELL | {"settlement_date": due})
    ledger.admit("A", control("0", "units"))
    if case == "trade_date_only":
        ledger.admit("A", control("79"))
    else:
        if case != "settled_only":
            ledger.admit(
                "A",
                control(
                    "78" if case == "pending_difference" else "79", basis="pending"
                ),
                basis="pending",
            )
        if case != "pending_only":
            ledger.admit(
                "A",
                control(
                    "0.01" if case == "nonzero" else "0",
                    basis="settled",
                    rounding="half_even" if case == "rounded_zero" else None,
                ),
                basis="settled",
                original=case != "no_original",
            )
    if case == "quarantine":
        held = ledger.admit("A", {"kind": "unsupported"}, stage="approve")
        post(db, held, held.revision)
    result = reconcile(db, ledger.cut())
    assert not result.verified_accounts and result.statuses[0].cash == "incomplete"
    unproven = next(
        c for c in result.checks if c.dimension == "cash" and c.basis != "pending"
    )
    assert unproven.reason and unproven.expected is unproven.projected is None
    if case == "nonzero":
        assert unproven.actual == Decimal("0.01") and unproven.delta is None


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("variant", ["rounding", "precision", "cut", "uniform"])
def test_exhaustive_unit_omissions_need_one_rule_in_document_order(
    db, ledger, monkeypatch, reverse, variant
):
    ledger.admit(
        "A",
        OPEN,
        OPEN | {"instrument_ref": "XNYS:BETA"},
        OPEN | {"instrument_ref": "XNYS:GAMMA", "quantity": "0.004"},
    )
    rule = {"exhaustive": True, "rounding": "half_even"}
    other = (
        rule
        | {
            "rounding": {"rounding": None},
            "precision": {"precision": 3},
            "cut": {"cut": None, "reference": "local_day_end"},
            "uniform": {},
        }[variant]
    )
    rows = [
        control("2", "units", **rule),
        control("2", "units", **other) | {"instrument_ref": "XNYS:BETA"},
    ]
    if reverse:
        rows.reverse()
    # Force the random-ID sort to disagree with the document's line order.
    ids = iter(UUID(int=i) for i in (3, 2, 1))
    monkeypatch.setattr("desk.imports.uuid4", lambda: next(ids))
    statement = ledger.admit("A", *rows)
    result = reconcile(db, ledger.cut())
    omitted = next(
        c for c in result.checks if c.commodity == ledger.securities["GAMMA"].id
    )
    if variant == "uniform":
        assert result.verified_accounts and omitted.implied_zero
        assert omitted.control_id == statement.controls[0].id
        assert omitted.delta == Decimal("-0.004")
    else:
        assert not result.verified_accounts and not omitted.implied_zero
        assert omitted.reason == "missing_control" and omitted.actual is None


def narrow_coverage_to_july(db, ledger, prior):
    snapshot = scope_at(db, ledger.owner, date(2024, 7, 31), prior.known_revision)
    account = next(a for a in snapshot.accounts if a.id == ledger.ids["A"])
    coverage = Interval(start=date(2024, 6, 1), end=date(2024, 8, 1))
    onboard(
        db,
        MandateDraft(
            owner_id=ledger.owner,
            expected_revision=prior.known_revision,
            effective=snapshot.effective,
            mandate=snapshot.mandate,
            restrictions=(),
            accounts=(account.model_copy(update={"coverage": coverage}),),
        ),
    )


@pytest.mark.parametrize(
    "ledger", [Interval(start=date(2024, 6, 1), end=date(2024, 9, 1))], indirect=True
)
@pytest.mark.parametrize(
    "case",
    [
        "future_quarantine",
        "future_candidate",
        "void",
        "corroboration",
        "ambiguous",
        "quarantine",
    ],
)
def test_coverage_zones_follow_replay_at_new_york_close(db, ledger, case):
    from desk.journal import void

    at = "2024-08-01T04:00:00Z"
    zone = "Australia/Sydney"
    ledger.admit(
        "A", DEPOSIT, control("100", cut=at) | {"effective_date": "2024-07-31"}
    )
    if case in ("quarantine", "future_quarantine"):
        start = date(2024, 8, 1 if case == "quarantine" else 2)
        held = ledger.admit(
            "A",
            {"kind": "unsupported", "effective_date": start.isoformat()},
            zone=zone,
            period=Interval(start=start, end=date(2024, 9, 1)),
            stage="approve",
        )
        assert held.quarantines
        post(db, held, held.revision)
    elif case == "corroboration":
        assert ledger.admit("A", DEPOSIT, zone=zone).corroborations
    else:
        day = {
            "void": "2024-06-21",
            "future_candidate": "2024-08-05",
            "ambiguous": "2024-08-01",
        }[case]
        ledger.admit(
            "A", DEPOSIT | {"external_id": "other", "effective_date": day}, zone=zone
        )
        if case == "void":
            prior = ledger.cut(instant=at)
            void(
                db,
                replay(db, prior).events[-1].id,
                "reviewed void",
                prior.known_revision,
            )
    narrow_coverage_to_july(db, ledger, ledger.cut(instant=at))
    result = reconcile(db, ledger.cut(instant=at))
    (status,) = result.statuses
    if case in ("ambiguous", "quarantine"):
        assert status.ownership == "missing_scope" and not result.verified_accounts
        assert (
            "cut_ambiguous" if case == "ambiguous" else "quarantine"
        ) in status.reasons
    else:
        assert status.ownership == "included" and result.verified_accounts == (
            ledger.ids["A"],
        )
        assert not status.quarantines


@pytest.mark.parametrize(
    "ledger", [Interval(start=date(2024, 6, 1), end=date(2024, 9, 1))], indirect=True
)
@pytest.mark.parametrize("zone", ["America/New_York", "Australia/Sydney"])
def test_corrected_midnight_uses_only_active_statement_days_and_zones(db, ledger, zone):
    at = "2024-08-01T04:00:00Z"
    ledger.admit("A", DEPOSIT)
    old = ledger.admit(
        "A", control("100", cut=at) | {"effective_date": "2024-08-01"}, zone=zone
    )
    # A later statement is already known, but is not active at this cut.
    ledger.admit(
        "A",
        control("100", cut="2024-08-02T00:00:00+10:00")
        | {"effective_date": "2024-08-01"},
        zone="Australia/Sydney",
    )
    prior = ledger.cut(instant=at)
    narrow_coverage_to_july(db, ledger, prior)
    new = ledger.admit("A", control("100", cut=at) | {"effective_date": "2024-07-31"})
    before = ledger.cut(instant=at)
    assert reconcile(db, before).statuses[0].ownership == "missing_scope"
    resolve_gap(
        db,
        decision(
            ledger,
            "correct",
            control_id=old.controls[0].id,
            evidence_id=new.controls[0].id,
            starts_at=before.as_of,
            ends_at=before.as_of,
        ),
    )
    result = reconcile(db, ledger.cut(instant=at))
    assert result.verified_accounts and result.statuses[0].ownership == "included"
    assert [c.control_id for c in result.checks] == [new.controls[0].id]
    assert not reconcile(db, before).verified_accounts
    assert reconcile(db, prior).verified_accounts


def test_unknown_cut_in_same_document_prevents_exhaustive_omission(db, ledger):
    ledger.admit("A", {"kind": "opening_cash", "currency": "AUD", "gross": "0"})
    statement = ledger.admit(
        "A",
        DEPOSIT,
        control("100", exhaustive=True),
        control("100", exhaustive=True, cut=None)
        | {"currency": "AUD", "effective_date": "2024-06-29"},
    )
    result = reconcile(db, ledger.cut())
    (aud,) = [c for c in result.checks if c.commodity == "AUD"]
    assert not aud.implied_zero and aud.reason == "cut_unknown"
    assert str(aud.actual) == "100" and aud.control_id == statement.controls[1].id
    assert not result.verified_accounts


@pytest.mark.parametrize("cut", [T, None])
def test_corrected_exhaustive_row_was_not_an_omission(db, ledger, cut):
    ledger.admit("A", DEPOSIT, DEPOSIT | {"external_id": "other", "currency": "AUD"})
    old = ledger.admit(
        "A",
        control("100", exhaustive=True),
        control("101", exhaustive=True, cut=cut) | {"currency": "AUD"},
    )
    new = ledger.admit("A", control("100") | {"currency": "AUD"})
    resolve_gap(
        db,
        decision(
            ledger,
            "correct",
            control_id=old.controls[1].id,
            evidence_id=new.controls[0].id,
        ),
    )
    result = reconcile(db, ledger.cut())
    assert result.verified_accounts and len(result.checks) == 2
    assert not any(c.implied_zero for c in result.checks)


@pytest.mark.parametrize(
    ("units", "reason"), [(None, "missing_control"), ("10", "difference"), ("2", None)]
)
def test_aggregate_basis_needs_verified_units_but_keeps_proven_cost(
    db, ledger, units, reason
):
    ledger.admit(
        "A",
        OPEN | {"details_json": '{"basis_aud":"80","acquired":"2024-06-01"}'},
        DEPOSIT,
    )
    ledger.admit("A", control("100" if reason else "99"))
    if units:
        ledger.admit("A", control(units, "units"))
    cut = ledger.cut()
    result = reconcile(db, cut)
    (status,) = result.statuses
    assert next(c.reason for c in result.checks if c.dimension == "units") == reason
    assert status.cash == ("verified" if reason else "incomplete")
    assert status.quantity == status.basis == ("incomplete" if reason else "verified")
    (lot,) = inventory(replay(db, cut)).lots
    assert lot.basis_aud == Decimal(80) and lot.basis_reason is None


@pytest.mark.parametrize(
    "action", ["allocation", "release", "clearance", "other_tranche"]
)
def test_transferred_award_depends_on_its_own_tranche_evidence(
    db, ledger, tmp_path, action
):
    origins = {
        "allocation": ledger.admit(
            "A", award("allocation", 10, "2", restriction="restricted")
        ),
        "other_tranche": ledger.admit("A", award("allocation", 10, "3", tranche="b")),
    }
    ledger.admit("A", award("delivery", 13, "2"))
    ledger.admit("A", transfer(ledger, "B", "-2", parcel_ref="delivery-a"))
    ledger.admit("B", transfer(ledger, "A", "2"), control("2", "units"))
    ledger.admit("C", DEPOSIT, control("100"))
    before_release = ledger.cut("B")
    origins["release"] = ledger.admit(
        "A", award("release", 24, "2", restriction="cleared")
    )
    origins["clearance"] = ledger.admit("A", award("clearance", 25, "2"))
    cut = ledger.cut("B")
    (lot,) = inventory(replay(db, cut)).lots
    assert lot.restriction == "cleared" and lot.clearance
    (intact,) = reconcile(db, cut).statuses
    assert (
        intact.eligible
        and intact.quantity == "verified"
        and intact.basis == "incomplete"
    )
    lost = origins[action]
    if action == "release":
        db.execute(
            "UPDATE blob SET unavailable_at=clock_timestamp() WHERE digest=%s",
            (lost.original_digest,),
        )
    else:
        (tmp_path / "blobs" / lost.digest).write_bytes(b"corrupt")
    (status,) = reconcile(db, cut).statuses
    if action == "other_tranche":
        assert status.eligible and "evidence_unavailable" not in status.reasons
    else:
        assert not status.eligible and "evidence_unavailable" in status.reasons
        assert reconcile(db, ledger.cut("BC")).verified_accounts == (ledger.ids["C"],)
    if action in ("release", "clearance"):
        assert reconcile(db, before_release).verified_accounts


@pytest.mark.parametrize("cash", [True, False])
@pytest.mark.parametrize("endpoint", ["A", "B"])
def test_boundary_transfer_rechecks_both_legs_only_for_dependent_scope(
    db, ledger, tmp_path, cash, endpoint
):
    seed = (
        DEPOSIT
        if cash
        else OPEN
        | {
            "external_id": "seed",
            "details_json": '{"basis_aud":"80","acquired":"2024-06-01"}',
        }
    )
    ledger.admit("A", seed)
    outbound = transfer(
        ledger, "B", "-1", cash=cash, **({} if cash else {"parcel_ref": "seed"})
    )
    inbound = transfer(ledger, "A", "1", cash=cash, day=24)
    sent = ledger.admit("A", outbound)
    received = ledger.admit("B", inbound)
    dimension = "cash" if cash else "units"
    ledger.admit("A", control("99" if cash else "1", dimension))
    ledger.admit("B", control("1", dimension))
    ledger.admit("C", DEPOSIT, control("100"))
    cut = ledger.cut(endpoint + "C")
    intact = reconcile(db, cut)
    assert set(intact.verified_accounts) == set(cut.scope)
    assert len(intact.checks) == 2 and {c.account_id for c in intact.checks} == set(
        cut.scope
    )
    for batch in (sent, received):
        path = tmp_path / "blobs" / batch.original_digest
        original = path.read_bytes()
        path.write_bytes(b"changed")
        lost = reconcile(db, cut)
        assert lost.verified_accounts == (ledger.ids["C"],)
        (affected,) = [s for s in lost.statuses if s.account_id == ledger.ids[endpoint]]
        assert "evidence_unavailable" in affected.reasons
        path.write_bytes(original)
        assert reconcile(db, cut) == intact


def test_transit_requires_receipt_proof_at_knowledge_revision_not_future_balance(
    db, ledger, tmp_path
):
    at = "2024-06-24T04:00:00Z"

    def closing(amount):
        return control(amount, cut=at) | {"effective_date": "2024-06-23"}

    ledger.admit("A", DEPOSIT, transfer(ledger, "B", "-1", cash=True), closing("99"))
    ledger.admit("B", DEPOSIT, closing("100"))
    receipt = transfer(ledger, "A", "1", cash=True, day=25)
    ledger.admit("B", receipt)
    prior = ledger.cut("AB", at)
    book = replay(db, prior)
    assert book.balance("transit", "USD") == Decimal(1)
    assert book.balance("settled", "USD") == Decimal(199)
    assert len(reconcile(db, prior).verified_accounts) == 2
    confirmation = ledger.admit("B", receipt)
    assert confirmation.corroborations
    current = ledger.cut("AB", at)
    assert len(reconcile(db, current).verified_accounts) == 2
    (tmp_path / "blobs" / confirmation.digest).unlink()
    assert len(reconcile(db, prior).verified_accounts) == 2
    result = reconcile(db, current)
    assert not result.verified_accounts
    assert (
        "evidence_unavailable"
        in next(s for s in result.statuses if s.account_id == ledger.ids["A"]).reasons
    )
    assert replay(db, current).balance("transit", "USD") == Decimal(1)
