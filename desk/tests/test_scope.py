from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from desk.scope import (
    Account,
    Alias,
    AliasAssignment,
    Instrument,
    Interval,
    Mandate,
    MandateDraft,
    Ownership,
    Restriction,
    next_revision,
    onboard,
    resolve,
    scope_at,
)

START = date(2020, 1, 1)
BEFORE = date(2021, 12, 31)
CHANGE = date(2022, 1, 1)
HISTORY = Interval(start=START, end=None)


def account(label, *, kind="native", status="verified_sole"):
    return Account(
        id=uuid4(),
        provider="fixture",
        entity="fixture-au",
        product="shares",
        private_key=uuid4(),
        masked_label=label,
        mode="real",
        kind=kind,
        coverage=HISTORY,
        exclusion_reason=None,
        ownership=Ownership(
            status=status,
            effective=HISTORY,
            evidence_id=uuid4() if status == "verified_sole" else None,
            share=Decimal(1) if status == "verified_sole" else None,
        ),
    )


def instrument():
    return Instrument(
        id=uuid4(),
        issuer_id=uuid4(),
        security_class="ordinary",
        kind="equity",
        quote_currency="AUD",
        quote_unit="share",
        multiplier=Decimal("1.00"),
    )


@pytest.fixture
def draft():
    first, second = instrument(), instrument()
    return MandateDraft(
        owner_id=uuid4(),
        expected_revision=0,
        effective=HISTORY,
        mandate=Mandate(
            residency="unknown",
            income_definition="unknown",
            source_validity_days=None,
            review_minutes=None,
            monthly_target_aud=None,
            monthly_ceiling_aud=None,
        ),
        accounts=(
            account("native"),
            account("mirror", kind="mirror"),
            account("pending", status="unknown"),
        ),
        instruments=(first, second),
        aliases=(
            AliasAssignment(
                id=uuid4(),
                namespace="ticker",
                venue="XASX",
                value="TEST",
                instrument_id=first.id,
                effective=HISTORY,
            ),
        ),
        restrictions=(
            Restriction(
                instrument_id=first.id,
                effective=HISTORY,
                status="restricted",
                evidence_id=uuid4(),
            ),
        ),
    )


@pytest.fixture
def scope_at_date_case(db, draft):
    first_revision = onboard(db, draft)
    original = scope_at(db, draft.owner_id, CHANGE, first_revision)
    ticker = Alias(
        owner_id=draft.owner_id, namespace="ticker", venue="XASX", value="TEST"
    )
    old = draft.aliases[0]
    closed = old.model_copy(
        update={
            "id": uuid4(),
            "supersedes": old.id,
            "effective": Interval(start=START, end=CHANGE),
        }
    )
    reused = old.model_copy(
        update={
            "id": uuid4(),
            "instrument_id": draft.instruments[1].id,
            "effective": Interval(start=CHANGE, end=None),
        }
    )
    other = old.model_copy(update={"id": uuid4(), "venue": "XNYS"})
    change = draft.model_copy(
        update={
            "expected_revision": first_revision,
            "instruments": (),
            "aliases": (reused, closed, other),
            "mandate": draft.mandate.model_copy(update={"review_minutes": 30}),
        }
    )
    second_revision = onboard(db, change)
    current = scope_at(db, draft.owner_id, CHANGE, second_revision)
    assert current.mandate.review_minutes == 30
    assert original.mandate.review_minutes is None
    assert original.restrictions == draft.restrictions
    assert original.mandate.residency == "unknown"
    assert resolve(db, ticker, BEFORE) == old.instrument_id
    assert resolve(db, ticker, CHANGE) == reused.instrument_id
    assert resolve(db, ticker, date(2019, 12, 31)) is None
    assert (
        resolve(
            db, ticker.model_copy(update={"known_revision": first_revision}), CHANGE
        )
        == old.instrument_id
    )
    return SimpleNamespace(
        included={
            a.masked_label
            for a in current.accounts
            if a.disposition(CHANGE) == "included"
        },
        unverified={
            a.masked_label
            for a in current.accounts
            if a.disposition(CHANGE) == "unverified"
        },
        before=resolve(db, ticker, BEFORE),
        after=resolve(db, ticker, CHANGE),
        ambiguous=resolve(db, ticker.model_copy(update={"venue": None}), CHANGE),
        old_revision_unchanged=scope_at(db, draft.owner_id, CHANGE, first_revision)
        == original,
    )


def test_scope_at_date(scope_at_date_case):
    r = scope_at_date_case
    assert r.included == {"native"} and r.unverified == {"pending"}
    assert r.before != r.after and r.ambiguous is None and r.old_revision_unchanged


def amended(draft, **changes):
    return draft.model_copy(
        update={"expected_revision": 1, "instruments": (), "aliases": (), **changes}
    )


def test_onboard_date_limits_and_explicit_exclusion(db, draft):
    assert onboard(db, draft) == 1
    end = Interval(start=START, end=CHANGE)
    native = draft.accounts[0]
    expired = native.model_copy(
        update={"ownership": native.ownership.model_copy(update={"effective": end})}
    )
    policy = draft.mandate.model_copy(
        update={
            "monthly_ceiling_aud": Decimal("12.00"),
            "monthly_target_aud": Decimal("0.00"),
            "source_validity_days": 0,
            "drawdown_review": Decimal("0.0450"),
            "portfolio_benchmark_id": draft.instruments[0].id,
        }
    )
    restricted = draft.restrictions[0].model_copy(update={"effective": end})
    accounts = (
        expired,
        account("joint", status="joint"),
        account("entity", status="entity"),
        account("opt_out").model_copy(update={"exclusion_reason": "owner choice"}),
        account("gap").model_copy(update={"coverage": None}),
        account("partial").model_copy(update={"coverage": end}),
    )
    assert (
        onboard(
            db,
            amended(
                draft,
                accounts=accounts,
                mandate=policy,
                effective=Interval(start=BEFORE, end=None),
                restrictions=(restricted,),
            ),
        )
        == 2
    )
    assert scope_at(db, draft.owner_id, START, 2).revision == 1
    assert scope_at(db, draft.owner_id, START, 0) is None
    assert scope_at(db, draft.owner_id, BEFORE, 2).restrictions == (restricted,)
    current = scope_at(db, draft.owner_id, CHANGE, 2)
    assert current.restrictions == ()
    assert current.mandate == policy
    assert current.mandate.model_dump(mode="json")["monthly_target_aud"] == "0.00"
    assert str(current.mandate.drawdown_review) == "0.0450"
    assert {a.masked_label: a.disposition(CHANGE) for a in current.accounts} == {
        "native": "unverified",
        "joint": "unverified",
        "entity": "unverified",
        "opt_out": "excluded",
        "gap": "missing_coverage",
        "partial": "missing_coverage",
    }


def test_onboard_rejects_overlap_and_rolls_back_supersession(db, draft):
    onboard(db, draft)
    original = draft.aliases[0]
    conflict = original.model_copy(
        update={"id": uuid4(), "instrument_id": draft.instruments[1].id}
    )
    replacement = original.model_copy(update={"id": uuid4(), "supersedes": original.id})
    for aliases in [(conflict,), (replacement, conflict)]:
        with pytest.raises(ValueError, match="overlap"):
            onboard(db, amended(draft, aliases=aliases))
        assert db.execute("SELECT revision FROM owner").fetchone() == (1,)
        assert db.execute("SELECT id, superseded_at FROM alias").fetchall() == [
            (original.id, None)
        ]
    assert onboard(db, amended(draft, aliases=(replacement,))) == 2
    with pytest.raises(ValueError, match="not current"):
        onboard(db, amended(draft, expected_revision=2, aliases=(replacement,)))


def test_onboard_rejects_stale_revision_and_cross_owner_links(db, draft):
    onboard(db, draft)
    foreign = uuid4()
    with pytest.raises(ValueError, match="owner"):
        onboard(db, draft.model_copy(update={"owner_id": foreign}))
    assert scope_at(db, foreign, CHANGE, 1) is None
    assert (
        resolve(
            db,
            Alias(owner_id=foreign, namespace="ticker", venue="XASX", value="TEST"),
            CHANGE,
        )
        is None
    )
    absent = draft.restrictions[0].model_copy(update={"instrument_id": uuid4()})
    with pytest.raises(ValueError, match="identity"):
        onboard(db, amended(draft, restrictions=(absent,)))
    with next_revision(db, draft.owner_id, 1) as revision:
        assert revision == 2
    with pytest.raises(ValueError, match="stale"):
        onboard(db, amended(draft))
    assert scope_at(db, draft.owner_id, CHANGE, 2).revision == 1
    assert onboard(db, amended(draft, expected_revision=2)) == 3
    assert db.execute("SELECT revision FROM revision ORDER BY revision").fetchall() == [
        (1,),
        (2,),
        (3,),
    ]


def test_account_key_is_immutable_and_unique_per_provider_entity(db, draft):
    onboard(db, draft)
    native = draft.accounts[0]
    for change in ({"kind": "mirror"}, {"id": uuid4()}, {"private_key": uuid4()}):
        with pytest.raises(ValueError, match="identity"):
            onboard(db, amended(draft, accounts=(native.model_copy(update=change),)))
    separate = native.model_copy(update={"id": uuid4(), "entity": "different"})
    assert onboard(db, amended(draft, accounts=(native, separate))) == 2


def test_paper_missing_coverage_and_unsubstantiated_claims_rejected(draft):
    native = draft.accounts[0].model_dump()
    with pytest.raises(ValidationError):
        Account(**(native | {"mode": "paper"}))
    native.pop("coverage")
    with pytest.raises(ValidationError):
        Account(**native)
    for patch in ({"share": None}, {"share": Decimal("0.5")}, {"evidence_id": None}):
        with pytest.raises(ValidationError):
            Ownership(**(native["ownership"] | patch))
    with pytest.raises(ValidationError):
        Restriction(
            **(
                draft.restrictions[0].model_dump()
                | {"status": "cleared", "evidence_id": None}
            )
        )
    with pytest.raises(ValidationError):
        Interval(start=CHANGE, end=CHANGE)
    with pytest.raises(ValidationError):
        AliasAssignment(**(draft.aliases[0].model_dump() | {"venue": None}))


def test_mandate_requires_explicit_unknowns_and_decimal_strings(draft):
    policy = draft.mandate
    for required in (
        "residency",
        "source_validity_days",
        "review_minutes",
        "monthly_target_aud",
        "monthly_ceiling_aud",
    ):
        with pytest.raises(ValidationError):
            Mandate(**policy.model_dump(exclude={required}))
    for changes in (
        {"monthly_target_aud": "4", "monthly_ceiling_aud": "3"},
        {"source_validity_days": -1},
        {"review_minutes": 61},
        {"drawdown_review": "1.1"},
        {"monthly_target_aud": "1e20"},
        {"monthly_target_aud": "0.0000000000000000001"},
        {"monthly_target_aud": "NaN"},
        {"monthly_target_aud": 1.5},
    ):
        with pytest.raises(ValidationError):
            Mandate(**(policy.model_dump() | changes))
    payload = policy.model_dump_json(exclude={"monthly_target_aud"})[:-1]
    with pytest.raises(ValidationError):
        Mandate.model_validate_json(payload + ',"monthly_target_aud":1.5}')
    assert Mandate.model_validate_json(
        payload + ',"monthly_target_aud":"1.50"}'
    ).monthly_target_aud == Decimal("1.50")
    assert MandateDraft.model_validate_json(draft.model_dump_json()) == draft
