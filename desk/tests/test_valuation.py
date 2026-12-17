import csv
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from desk import evidence
from desk.db import Cut
from desk.exposure import ShockSet, expose
from desk.imports import HEADER, ImportScope, approve, preview
from desk.journal import post
from desk.reconcile import reconcile
from desk.scope import (
    Account,
    AliasAssignment,
    Instrument,
    Interval,
    Mandate,
    MandateDraft,
    Ownership,
    Restriction,
    onboard,
    scope_at,
)
from desk.valuation import (
    FX,
    ConstituentSet,
    Netting,
    Price,
    Sleeve,
    Weight,
    record_marks,
    value,
)

T = datetime(2024, 6, 20, 12, tzinfo=UTC)
DAY = timedelta(days=1)


def row(kind, symbol=None, units=None, gross=None, currency="AUD", day=10, **details):
    return {
        "kind": kind,
        "external_id": str(uuid4()),
        "effective_date": f"2024-06-{day:02}",
        "instrument_ref": f"XASX:{symbol}" if symbol else None,
        "quantity": units,
        "gross": gross,
        "currency": currency if gross is not None else None,
        "details_json": json.dumps(details),
    }


def control(
    amount, symbol=None, currency="AUD", basis="trade_date", *, cut=T, day=20, **details
):
    return row(
        "control",
        symbol,
        amount if symbol else None,
        None if symbol else amount,
        currency,
        day=day,
        basis=basis,
        dimension="award" if "tranche" in details else "units" if symbol else "cash",
        cut=cut.isoformat(),
        precision=2,
        **details,
    )


@pytest.fixture
def ledger(db, tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(tmp_path / "blobs"))
    period = Interval(start=date(2024, 6, 1), end=date(2024, 7, 1))
    owner = uuid4()
    accounts = tuple(
        Account(
            id=uuid4(),
            provider="synthetic",
            entity="test",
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
        for name in "AB"
    )
    a, b = (item.id for item in accounts)
    securities = {
        symbol: Instrument(
            id=uuid4(),
            issuer_id=uuid4(),
            security_class="ordinary",
            kind=kind,
            quote_currency=currency,
            quote_unit="share",
            multiplier=multiplier,
        )
        for symbol, kind, currency, multiplier in (
            ("ONE", "etf", "AUD", "1"),
            ("TWO", "etf", "AUD", "1"),
            ("US", "equity", "USD", "5"),
            ("AU", "equity", "AUD", "1"),
        )
    }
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
                source_validity_days=3,
                review_minutes=None,
                monthly_target_aud=None,
                monthly_ceiling_aud=None,
                portfolio_benchmark_id=securities["US"].id,
            ),
            aliases=tuple(
                AliasAssignment(
                    id=uuid4(),
                    namespace="ticker",
                    venue="XASX",
                    value=symbol,
                    instrument_id=s.id,
                    effective=period,
                )
                for symbol, s in securities.items()
            ),
        ),
    )

    def admit(account, *rows, basis="trade_date", zone="UTC"):
        ref = str(uuid4())
        original = tmp_path / "statement.txt"
        original.write_text(ref + json.dumps(rows))
        scope = ImportScope(
            owner_id=owner,
            account_id=account,
            source_ref=ref,
            period=period,
            basis=basis,
            zone=zone,
            issued=T.date(),
            observed=T,
            rights="synthetic",
            retain_until=None,
            parser_version="canonical/1",
            mapping_version="reviewed/1",
            original=original,
        )
        path = tmp_path / "rows.csv"
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, HEADER.split(","))
            writer.writeheader()
            for i, item in enumerate(rows, 1):
                writer.writerow(
                    {
                        "account_ref": str(account),
                        "source_ref": ref,
                        "locator": f"page:1/item:{i}",
                        "group_ref": f"g{i}",
                    }
                    | item
                )
        p = preview(db, path, scope)
        batch = approve(db, p.id, p.revision)
        assert not batch.quarantines
        post(db, batch, batch.revision)

    def rev():
        return db.execute("SELECT revision FROM owner").fetchone()[0]

    def result(*accounts, revision=None, at=T):
        return reconcile(
            db, Cut(as_of=at, scope=accounts or (a,), known_revision=revision or rev())
        )

    def marks(*items):
        return record_marks(db, owner, rev(), items)

    def citation(**changes):
        return {
            "source": "reviewed statement",
            "licence": "synthetic",
            "locator": "page:1/item:1",
            "digest": digest,
            "effective_at": T - DAY,
            "available_at": T - DAY,
            "valid_until": T + DAY,
        } | changes

    def price(symbol, amount, **changes):
        s = securities[symbol]
        return Price(
            **citation(
                instrument_id=s.id,
                currency=s.quote_currency,
                quote_unit=s.quote_unit,
                unadjusted=True,
                price=amount,
                **changes,
            )
        )

    def fx(amount="2", **changes):
        return FX(**citation(currency="USD", aud_per_unit=amount, **changes))

    def weights(symbol, *entries, leveraged=False, **changes):
        return ConstituentSet(
            **citation(
                instrument_id=securities[symbol].id,
                weights=entries,
                leveraged=leveraged,
                **changes,
            )
        )

    with db.transaction():
        digest = evidence.store(db, b"synthetic dated marks", None)
    return SimpleNamespace(
        a=a,
        b=b,
        owner=owner,
        rev=rev,
        admit=admit,
        result=result,
        marks=marks,
        price=price,
        fx=fx,
        weights=weights,
        securities=securities,
        citation=citation,
        issuer=securities["US"].issuer_id,
        digest=digest,
    )


def amount(buckets, key):
    return next(item.aud for item in buckets if item.key == str(key))


def text(value):
    return format(value.normalize(), "f")


@pytest.fixture
def lookthrough_case(db, ledger):
    x = ledger
    symbols = ("ONE", "TWO", "US")
    x.admit(x.a, *(row("opening_units", s, "1") for s in symbols))
    x.admit(x.a, *(control("1", s) for s in symbols))
    too_late = x.weights(
        "ONE",
        Weight(issuer_id=x.issuer, fraction="1"),
        effective_at=T,
        available_at=T + DAY,
    )
    x.marks(
        x.price("ONE", "100"),
        x.price("TWO", "100"),
        x.price("US", "5", exposure_currency="USD"),
        x.fx(valid_until=T - timedelta(seconds=1)),
        x.weights("ONE", Weight(issuer_id=x.issuer, fraction="0.60")),
        x.weights("TWO", Weight(issuer_id=x.issuer, fraction="0.20")),
        too_late,
    )
    old = x.result()
    stale = value(db, old)
    x.marks(x.fx())
    nav = value(db, x.result())
    assert value(db, old) == stale
    assert nav.benchmarks[0].unit_aud == 50
    assert nav.reconciliation.statuses[0].basis == "incomplete"
    result = expose(nav, nav.sets, ShockSet(employer_id=x.issuer, employer="-0.10"))
    assert result.unmodelled_aud == 120
    return SimpleNamespace(
        nav=text(nav.nav_aud),
        issuer=text(amount(result.by_issuer, x.issuer)),
        unknown=text(amount(result.by_issuer, "unknown")),
        stressed_nav=text(result.stressed_nav_aud),
        stale_excluded=stale.nav_aud == 200
        and any(r.reason == "fx_stale" for r in stale.exclusions),
        future_used=too_late in nav.sets,
    )


def test_lookthrough(lookthrough_case):
    r = lookthrough_case
    assert (r.nav, r.issuer, r.unknown) == ("250", "130", "120")
    assert r.stressed_nav == "237" and r.stale_excluded and not r.future_used


@pytest.mark.parametrize(
    ("fractions", "leveraged"),
    [(("0.7", "0.4"), False), (("-0.1", "0.9"), False), (("1",), True)],
)
def test_invalid_decomposition_stays_unknown(db, ledger, fractions, leveraged):
    x = ledger
    x.admit(x.a, row("opening_units", "ONE", "1"))
    x.admit(x.a, control("1", "ONE"))
    x.marks(
        x.price("ONE", "100"),
        x.weights(
            "ONE",
            *(Weight(issuer_id=uuid4(), fraction=w) for w in fractions),
            leveraged=leveraged,
        ),
    )
    nav = value(db, x.result())
    r = expose(nav, nav.sets, ShockSet(broad="-0.2"))
    assert (
        amount(r.by_issuer, "unknown") == r.unmodelled_aud == r.stressed_nav_aud == 100
    )
    assert r.slices[0].reason == "invalid_weights"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("broad", "180"),
        ("commodity", "190"),
        ("employer", "170"),
        ("fx", "205"),
        ("income", "200"),
        ("combined", "158.50"),
    ],
)
def test_shocks_one_local_move_then_evidenced_fx(db, ledger, scenario, expected):
    x = ledger
    x.admit(x.a, row("opening_units", "ONE", "1"), row("opening_units", "US", "1"))
    x.admit(x.a, control("1", "ONE"), control("1", "US"))
    commodity = uuid4()
    x.marks(
        x.price("ONE", "150"),
        x.price("US", "5", exposure_currency="USD"),
        x.fx(),
        x.weights(
            "ONE",
            Weight(issuer_id=x.issuer, fraction="0.333333333333333333", currency="AUD"),
            Weight(
                issuer_id=commodity, fraction="0.333333333333333333", currency="AUD"
            ),
            Weight(issuer_id=uuid4(), fraction="0.333333333333333334", currency="AUD"),
        ),
    )
    nav = value(db, x.result())
    options = {
        "broad": {"broad": "-0.1"},
        "commodity": {"commodity": "-0.2", "commodity_ids": (commodity, x.issuer)},
        "employer": {"employer": "-0.3", "employer_id": x.issuer},
        "fx": {"usd_aud": "0.1"},
        "income": {"income_loss_aud": "40"},
    }
    if scenario == "commodity":
        options[scenario]["commodity_ids"] = (commodity,)
    shocks = ShockSet(
        **(
            {k: v for d in options.values() for k, v in d.items()}
            if scenario == "combined"
            else options[scenario]
        )
    )
    r = expose(nav, nav.sets, shocks)
    assert r.stressed_nav_aud.quantize(Decimal("0.01")) == Decimal(expected)
    assert r.income_loss_aud == (40 if scenario in ("income", "combined") else None)
    assert sum(item.aud for item in r.slices) == nav.nav_aud
    assert amount(r.by_currency, "USD") == 50


def test_mark_boundaries_revision_and_evidence_loss(db, ledger):
    x = ledger
    x.admit(x.a, row("opening_units", "US", "1"))
    x.admit(x.a, control("1", "US"))
    first = x.marks(
        x.price("US", "5", valid_until=T),
        x.fx(),
        x.price("US", "40", effective_at=T, available_at=T + DAY),
    )
    assert value(db, x.result()).nav_aud == 50
    x.marks(x.price("US", "6"))
    assert value(db, x.result()).nav_aud == 60
    assert value(db, x.result(revision=first)).nav_aud == 50
    db.execute("UPDATE blob SET unavailable_at=now() WHERE digest=%s", (x.digest,))
    nav = value(db, x.result())
    assert nav.nav_aud is None and "evidence_unavailable" in nav.exclusions[0].reason
    assert expose(nav, nav.sets, ShockSet()).stressed_nav_aud is None


def test_historical_flow_uses_latest_fx_published_by_cut_and_known_revision(db, ledger):
    x = ledger
    x.admit(x.a, row("deposit", gross="10", currency="USD"))
    x.admit(x.a, control("10", currency="USD"))
    boundary = value(db, x.result()).flows[0].visible_at
    window = {"effective_at": boundary, "valid_until": boundary}
    first = x.marks(x.fx("1", available_at=boundary, **window), x.fx("3"))
    corrected = x.fx("2", available_at=boundary + 5 * DAY, **window)
    x.marks(corrected)
    x.marks(x.fx("4", available_at=T + DAY, **window))

    nav = value(db, x.result())
    assert nav.flows[0].aud == 20 and nav.flows[0].reason is None
    assert nav.nav_aud == 30
    assert corrected in [o.mark for o in nav.observations]
    assert value(db, x.result(revision=first)).flows[0].aud == 10


def test_failed_quote_does_not_cite_unused_price(db, ledger):
    x = ledger
    x.admit(x.a, row("opening_units", "US", "1"))
    x.admit(x.a, control("1", "US"))
    price = x.price("US", "5")
    x.marks(price)
    nav = value(db, x.result())
    assert nav.exclusions[0].reason == nav.benchmarks[0].reason == "fx_missing"
    assert not nav.observations

    fx = x.fx()
    x.marks(fx)
    nav = value(db, x.result())
    assert {o.mark.id for o in nav.observations} == {price.id, fx.id}


def test_mandate_age_cap_and_explicit_zero(db, ledger):
    x = ledger
    x.admit(x.a, row("opening_units", "AU", "1"))
    x.admit(x.a, control("1", "AU"))
    x.marks(x.price("AU", "10", effective_at=T - 4 * DAY))
    assert value(db, x.result()).nav_aud is None
    x.marks(x.price("AU", "0", zero_confirmed=True))
    assert value(db, x.result()).nav_aud == 0


def test_reject_unsafe_observations_atomically(db, ledger):
    x = ledger
    rev = x.rev()
    p = x.price("AU", "3")
    for changes in (
        {"price": 1.2},
        {"price": "0"},
        {"price": "-1"},
        {"unadjusted": False},
        {"unadjusted": 1},
        {"price": "1.0000000000000000001"},
        {"available_at": T.replace(tzinfo=None)},
        {"valid_until": None},
        {"licence": ""},
        {"digest": "0" * 64},
        {"currency": "USD"},
        {"instrument_id": uuid4()},
        {"quote_unit": "contract"},
    ):
        with pytest.raises(ValueError):
            x.marks(x.fx(), p.model_copy(update=changes))
    with pytest.raises(ValueError):
        x.fx("0")
    with pytest.raises(ValueError):
        record_marks(db, x.owner, rev - 1, (p,))
    assert x.rev() == rev


@pytest.mark.parametrize(
    ("available", "debits", "reserves", "settled_reserves", "free", "shortfall"),
    [
        ("100", "61", "10", "10", "29", "0"),
        ("150", "61", "10", "10", "29", "0"),
        ("90", "61", "0", "10", "29", "0"),
        ("90", "0", "0", "10", "29", "0"),
        ("29", "0", "0", "10", "29", "0"),
        ("100", "0", "0", "0", "39", "0"),
        ("50", "61", "10", "10", "0", "21"),
        ("100", "0", "0", "49", "0", "10"),
    ],
)
def test_cash_netting_not_nav_or_inferred(
    db, ledger, available, debits, reserves, settled_reserves, free, shortfall
):
    x = ledger
    buy = row("buy", "AU", "2", "-60", price="30") | {
        "settlement_date": "2024-06-24",
        "fee": "1",
    }
    x.admit(x.a, row("deposit", gross="100", day=1), buy)
    x.admit(x.a, control("39"), control("2", "AU"))
    x.admit(x.a, control(available, basis="available"), basis="available")
    x.marks(x.price("AU", "30"))
    result = x.result()
    assert value(db, result).free_cash_aud is None
    key = next(c.control_id for c in result.checks if c.basis == "available")
    x.marks(
        Netting(
            **x.citation(
                account_id=x.a,
                currency="AUD",
                control_id=key,
                remaining_obligations=debits,
                remaining_reserves=reserves,
                remaining_settled_reserves=settled_reserves,
                effective_at=T,
                available_at=T,
            )
        )
    )
    nav = value(db, x.result())
    assert nav.nav_aud == 99 and nav.free_cash_aud == Decimal(free)
    assert nav.cash[0].shortfall == Decimal(shortfall)
    assert (nav.cash[0].settled, nav.cash[0].pending) == (100, -61)
    assert len(nav.flows) == 1 and nav.flows[0].aud == 100


def test_restricted_transit_once_and_shared_sleeves(db, ledger):
    x = ledger
    award = {"plan": "p", "grant": "g", "tranche": "t", "restriction": "restricted"}
    delivery = row("award", "AU", "10", "80", day=3, action="delivery", **award)
    x.admit(
        x.a,
        row("award", "AU", "10", day=1, action="allocation", **award),
        delivery,
        row(
            "transfer",
            "AU",
            "-4",
            day=5,
            counterparty_ref=str(x.b),
            reference="paired",
            parcel_ref=delivery["external_id"],
        ),
        row("opening_units", "AU", "1", day=2),
    )
    x.admit(
        x.b,
        row(
            "transfer", "AU", "4", day=24, counterparty_ref=str(x.a), reference="paired"
        ),
        row("opening_units", "AU", "2", day=2),
    )
    x.admit(
        x.a,
        control("7", "AU"),
        control("0", "AU", tranche="t", component="outstanding_undelivered"),
    )
    x.admit(x.b, control("2", "AU"))
    x.marks(
        x.price("AU", "10"),
        *(
            Sleeve(
                **x.citation(
                    account_id=account,
                    instrument_id=x.securities["AU"].id,
                    sleeve=sleeve,
                )
            )
            for account, sleeve in ((x.a, "core"), (x.b, "active"))
        ),
    )
    nav = value(db, x.result(x.a, x.b))
    assert nav.nav_aud == 130 and nav.free_cash_aud is None
    assert sum(p.aud for p in nav.positions if p.transit) == 40
    origin = nav.flows[0].event_id
    assert sum(p.aud for p in nav.positions if p.award_id == origin) == 100
    assert len(nav.flows) == 1 and nav.flows[0].aud == 80
    r = expose(nav, nav.sets, ShockSet())
    assert amount(r.by_restriction, "restricted") == 100
    assert amount(r.by_sleeve, "employee") == 100
    assert amount(r.by_sleeve, "active") == 20 and amount(r.by_sleeve, "core") == 10


def test_excluded_account_negative_cash_and_undated_fx_not_backfilled(db, ledger):
    x = ledger
    x.admit(x.a, row("withdrawal", gross="-10", currency="USD"))
    x.admit(x.a, control("-10", currency="USD"))
    x.admit(x.b, row("deposit", gross="200"))
    x.admit(x.b, control("201"))
    x.marks(x.fx())
    nav = value(db, x.result(x.a, x.b))
    assert nav.nav_aud == -20 and nav.exclusions[0].account_id == x.b
    assert len(nav.flows) == 1 and nav.flows[0].aud is None
    assert value(db, x.result(x.b)).nav_aud is None


def test_cash_requires_all_deductions_and_current_control(db, ledger):
    x = ledger
    x.admit(x.a, row("deposit", gross="100"))
    x.admit(x.a, control("100"))
    x.admit(x.a, control("100", basis="available"), basis="available")
    available = next(c for c in x.result().checks if c.basis == "available")
    fields = x.citation(
        account_id=x.a,
        currency="AUD",
        control_id=available.control_id,
        effective_at=T,
        available_at=T,
        remaining_obligations="0",
        remaining_reserves="0",
        remaining_settled_reserves="0",
    )
    for key in (
        "remaining_obligations",
        "remaining_reserves",
        "remaining_settled_reserves",
    ):
        with pytest.raises(ValueError):
            Netting(**{k: v for k, v in fields.items() if k != key})
    x.marks(Netting(**(fields | {"effective_at": T - DAY})))
    nav = value(db, x.result())
    assert nav.free_cash_aud is None and nav.cash[0].shortfall is None
    assert nav.cash[0].availability_reason == "netting_unconfirmed"
    assert not nav.observations
    confirmed = Netting(**fields)
    x.marks(confirmed)
    nav = value(db, x.result())
    assert nav.free_cash_aud == 100
    assert [o.mark for o in nav.observations] == [confirmed]
    # An available balance without a verified underlying cash pocket is not wealth.
    x.admit(x.a, control("30", currency="USD", basis="available"), basis="available")
    nav = value(db, x.result())
    assert nav.nav_aud == 100 and nav.free_cash_aud is None
    assert nav.exclusions[0].commodity == "USD"


def test_pending_credits_do_not_fund_debits(db, ledger):
    x = ledger
    pending = {"settlement_date": "2024-06-24", "fee": "0"}
    x.admit(
        x.a,
        row("deposit", gross="100", day=1),
        row("buy", "AU", "3", "-60", price="20") | pending,
        row("sell", "AU", "-1", "70", day=11, price="70") | pending,
    )
    x.admit(x.a, control("110"), control("2", "AU"))
    x.admit(x.a, control("110", basis="available"), basis="available")
    available = next(c for c in x.result().checks if c.basis == "available")
    x.marks(
        x.price("AU", "50"),
        Netting(
            **x.citation(
                account_id=x.a,
                currency="AUD",
                control_id=available.control_id,
                effective_at=T,
                available_at=T,
                remaining_obligations="0",
                remaining_reserves="0",
                remaining_settled_reserves="10",
            )
        ),
    )
    nav = value(db, x.result())
    assert nav.nav_aud == 210 and nav.free_cash_aud == 30
    assert nav.cash[0].pending == 10
    assert nav.positions[0].lot_id is None and nav.positions[0].units == 2


def test_unknown_sale_selection_preserves_proven_employee_origin(db, ledger):
    x = ledger
    award = {"plan": "p", "grant": "g", "tranche": "t", "restriction": "restricted"}
    x.admit(
        x.a,
        row("award", "AU", "10", day=1, action="allocation", **award),
        row("award", "AU", "10", "80", day=3, action="delivery", **award),
        row("opening_cash", gross="50", day=1),
        row("sell", "AU", "-3", "30", price="10")
        | {"settlement_date": "2024-06-24", "fee": "0"},
    )
    x.admit(
        x.a,
        control("80"),
        control("7", "AU"),
        control("0", "AU", tranche="t", component="outstanding_undelivered"),
    )
    price = x.price("AU", "10")
    x.marks(
        price,
        Sleeve(
            **x.citation(
                account_id=x.a, instrument_id=price.instrument_id, sleeve="active"
            )
        ),
    )
    nav = value(db, x.result())
    assert nav.nav_aud == 150
    (position,) = nav.positions
    assert position.sleeve == "employee" and position.restriction == "restricted"
    assert position.lot_id is None and position.units == 7
    assert [o.mark for o in nav.observations] == [price]


def test_age_caps_apply_to_fx_and_weights_at_exact_boundary(db, ledger):
    x = ledger
    x.admit(x.a, row("opening_units", "US", "1"), row("opening_units", "ONE", "1"))
    x.admit(x.a, control("1", "US"), control("1", "ONE"))
    weight = Weight(issuer_id=x.issuer, fraction="1", currency="USD")
    limit = T - 3 * DAY
    expired = limit - timedelta(microseconds=1)
    x.marks(
        x.price("ONE", "100"),
        x.price("US", "5"),
        x.fx(effective_at=expired),
        x.weights("ONE", weight, effective_at=expired),
    )
    nav = value(db, x.result())
    assert nav.nav_aud == 100 and nav.exclusions[0].reason == "fx_stale"
    assert not nav.sets
    assert expose(nav, nav.sets, ShockSet()).slices[0].reason == "weights_stale"
    x.marks(x.fx(effective_at=limit), x.weights("ONE", weight, effective_at=limit))
    nav = value(db, x.result())
    assert nav.nav_aud == 150 and len(nav.sets) == 1
    # USD listing alone is not evidence. Look-through on the AUD listing is.
    stress = expose(nav, nav.sets, ShockSet(broad="-0.1", usd_aud="0.1"))
    assert amount(stress.by_quote_currency, "USD") == 50
    assert amount(stress.by_currency, "USD") == 100
    assert amount(stress.by_currency, "unknown") == stress.unmodelled_aud == 50
    assert stress.stressed_nav_aud == 144
    assert sum(s.fx_applied for s in stress.slices) == 1


def set_policy(db, x, day, days, restrictions=()):
    scope = scope_at(db, x.owner, day, x.rev())
    effective = Interval(start=day, end=day + DAY)
    onboard(
        db,
        MandateDraft(
            owner_id=x.owner,
            expected_revision=x.rev(),
            effective=effective,
            accounts=scope.accounts,
            restrictions=tuple(
                Restriction(
                    instrument_id=x.securities[symbol].id,
                    effective=effective,
                    status=status,
                    evidence_id=uuid4(),
                )
                for symbol, status in restrictions
            ),
            mandate=scope.mandate.model_copy(
                update={
                    "source_validity_days": days,
                    "portfolio_benchmark_id": x.securities["ONE"].id,
                }
            ),
        ),
    )


@pytest.mark.parametrize(
    ("zone", "hour", "local_day"),
    [
        ("Australia/Sydney", 20, 21),
        ("America/New_York", 2, 19),
        ("America/New_York", 4, 19),  # midnight closes the prior day
    ],
)
def test_utc_benchmark_and_stricter_local_holding_policy(
    db, ledger, zone, hour, local_day
):
    x = ledger
    at = T.replace(hour=hour)
    for account, location, day in ((x.a, zone, local_day), (x.b, "UTC", 20)):
        x.admit(
            account,
            row("opening_units", "ONE", "1"),
            row("opening_units", "AU", "2"),
            zone=location,
        )
        x.admit(
            account,
            control("1", "ONE", cut=at, day=day),
            control("2", "AU", cut=at, day=day),
            zone=location,
        )
    set_policy(db, x, T.date().replace(day=local_day), 1, (("ONE", "restricted"),))
    fresh = {"effective_at": at, "available_at": at}
    aged = {"effective_at": at - 2 * DAY, "available_at": at - 2 * DAY}
    x.marks(
        x.price("ONE", "100", **fresh),
        x.price("AU", "10", **aged),
        x.weights("ONE", Weight(issuer_id=x.issuer, fraction="1"), **aged),
    )
    result = x.result(x.a, x.b, at=at)
    assert set(result.verified_accounts) == {x.a, x.b}
    nav = value(db, result)
    assert nav.nav_aud == 220 and nav.exclusions[0].reason == "price_stale"
    assert nav.exclusions[0].account_id == x.a
    assert nav.benchmarks[0].instrument_id == x.securities["US"].id
    stress = expose(nav, nav.sets, ShockSet(broad="-0.10"))
    assert amount(stress.by_restriction, "restricted") == 100
    assert amount(stress.by_issuer, "unknown") == 100
    assert stress.stressed_nav_aud == 208


@pytest.mark.parametrize(
    ("utc_status", "local_status", "expected"),
    [
        (None, "cleared", "unknown"),
        ("cleared", None, "unknown"),
        ("cleared", "unknown", "unknown"),
        ("cleared", "cleared", "cleared"),
        ("cleared", "restricted", "restricted"),
    ],
)
def test_clearance_requires_every_coverage_day(
    db, ledger, utc_status, local_status, expected
):
    x = ledger
    at = T.replace(hour=20)
    zone = "Australia/Sydney"
    award = {"plan": "p", "grant": "g", "tranche": "t"}
    x.admit(
        x.a,
        row("opening_units", "AU", "1", day=1),
        row("award", "AU", "1", day=2, action="allocation", **award),
        row("award", "AU", "1", "8", day=3, action="delivery", **award),
        row(
            "award", "AU", "1", day=4, action="release", restriction="cleared", **award
        ),
        zone=zone,
    )
    x.admit(
        x.a,
        control("2", "AU", cut=at, day=21),
        control(
            "0", "AU", cut=at, day=21, tranche="t", component="outstanding_undelivered"
        ),
        zone=zone,
    )
    for day, status in ((T.date(), utc_status), (T.date() + DAY, local_status)):
        if status:
            set_policy(db, x, day, 3, (("AU", status),))
    x.marks(x.price("AU", "10"))
    nav = value(db, x.result(at=at))
    assert {p.sleeve: p.restriction for p in nav.positions} == {
        "unknown": expected,
        "employee": expected,
    }


def test_missing_utc_policy_does_not_use_local_election(db, ledger):
    x = ledger
    at = datetime(2024, 7, 1, 4, tzinfo=UTC)
    zone = "America/New_York"
    x.admit(x.a, row("opening_units", "AU", "1"), zone=zone)
    x.admit(x.a, control("1", "AU", cut=at, day=30), zone=zone)
    x.marks(x.price("AU", "5", effective_at=at, available_at=at, valid_until=at))
    result = x.result(at=at)
    assert result.verified_accounts == (x.a,)
    nav = value(db, result)
    assert nav.nav_aud is None and nav.exclusions[0].reason == "policy_missing"
    assert not nav.benchmarks


@pytest.mark.parametrize("cap", [None, 2_147_483_647])
def test_null_or_long_mandate_cap_still_enforces_source_deadline(db, ledger, cap):
    x = ledger
    x.admit(x.a, row("opening_units", "AU", "1"))
    x.admit(x.a, control("1", "AU"))
    set_policy(db, x, T.date(), cap)
    x.marks(x.price("AU", "5", effective_at=T - 7 * DAY, valid_until=T))
    assert value(db, x.result()).nav_aud == 5
    x.marks(x.price("AU", "5", effective_at=T - 7 * DAY, valid_until=T - DAY))
    nav = value(db, x.result())
    assert nav.nav_aud is None and nav.exclusions[0].reason == "price_stale"


def test_pending_only_needs_independent_settled_zero(db, ledger):
    x = ledger
    trade = row("buy", "AU", "2", "-60", price="30") | {
        "settlement_date": "2024-06-24",
        "fee": "1",
    }
    x.admit(x.a, trade)
    x.admit(x.a, control("2", "AU"))
    x.admit(x.a, control("-61", basis="pending"), basis="pending")
    x.marks(x.price("AU", "30"))
    assert value(db, x.result()).nav_aud is None
    x.admit(x.a, control("0", basis="settled"), basis="settled")
    nav = value(db, x.result())
    assert nav.nav_aud == -1 and nav.free_cash_aud is None
    assert (nav.cash[0].settled, nav.cash[0].pending) == (0, -61)


def test_fund_cash_is_not_spendable_and_weights_are_revision_bound(db, ledger):
    x = ledger
    x.admit(x.a, row("opening_units", "ONE", "1"))
    x.admit(x.a, control("1", "ONE"))
    initial = x.weights("ONE", Weight(issuer_id=None, currency="USD", fraction="0.4"))
    prior = x.marks(x.price("ONE", "100"), initial)
    corrected = x.weights(
        "ONE", Weight(issuer_id=x.issuer, currency="AUD", fraction="1")
    )
    x.marks(corrected)
    scenario = ShockSet(broad="-0.1", usd_aud="0.2")
    before = value(db, x.result(revision=prior))
    assert not before.cash and before.free_cash_aud is None
    stress = expose(before, (initial, corrected), scenario)
    assert stress.stressed_nav_aud == 108 and stress.unmodelled_aud == 60
    assert amount(stress.by_issuer, "cash") == 40
    after = value(db, x.result())
    assert expose(after, (initial, corrected), scenario).stressed_nav_aud == 90
    assert expose(after, (initial,), scenario).unmodelled_aud == 100


def test_transferred_award_keeps_lineage_and_boundary_mark(db, ledger):
    x = ledger
    award = {"plan": "p", "grant": "g", "tranche": "t", "restriction": "restricted"}
    delivery = row("award", "AU", "4", "20", day=3, action="delivery", **award)
    x.admit(
        x.a,
        row("award", "AU", "4", day=1, action="allocation", **award),
        delivery,
        row(
            "transfer",
            "AU",
            "-4",
            day=5,
            counterparty_ref=str(x.b),
            reference="move",
            parcel_ref=delivery["external_id"],
        ),
    )
    x.admit(
        x.b,
        row("transfer", "AU", "4", day=7, counterparty_ref=str(x.a), reference="move"),
    )
    x.admit(x.b, control("4", "AU"))
    x.marks(
        x.price("AU", "10"),
        Sleeve(
            **x.citation(
                account_id=x.b, instrument_id=x.securities["AU"].id, sleeve="active"
            )
        ),
    )
    before = value(db, x.result(x.b))
    assert before.nav_aud == 40 and before.flows[0].reason == "price_missing"
    boundary = before.flows[0].visible_at
    x.marks(
        x.price(
            "AU",
            "8",
            effective_at=boundary,
            available_at=boundary + DAY,
            valid_until=boundary,
        )
    )
    nav = value(db, x.result(x.b))
    (flow,) = nav.flows
    assert flow.aud == 32 and nav.nav_aud == 40
    (position,) = nav.positions
    assert position.award_id and position.award_id != position.lot_id
    assert position.sleeve == "employee" and position.restriction == "restricted"
