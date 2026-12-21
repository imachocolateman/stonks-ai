import csv
import json
from datetime import UTC, date, datetime
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg.errors import CheckViolation
from pydantic import ValidationError

from desk import evidence
from desk.imports import ImportScope, approve, preview
from desk.scope import (
    Account,
    AliasAssignment,
    Instrument,
    Interval,
    Mandate,
    MandateDraft,
    Ownership,
    next_revision,
    onboard,
)

HEADER = [
    "account_ref",
    "source_ref",
    "locator",
    "kind",
    "external_id",
    "effective_date",
    "settlement_date",
    "instrument_ref",
    "quantity",
    "currency",
    "gross",
    "fee",
    "group_ref",
    "details_json",
]
START = date(2024, 1, 1)
PERIOD = Interval(start=START, end=date(2024, 2, 1))


def setup(db, provider="Pearler"):
    account = Account(
        id=uuid4(),
        provider=provider,
        entity="fixture",
        product="fixture",
        private_key=uuid4(),
        masked_label="test",
        mode="real",
        kind="native",
        coverage=PERIOD,
        exclusion_reason=None,
        ownership=Ownership(
            status="verified_sole", effective=PERIOD, evidence_id=uuid4(), share="1"
        ),
    )
    security = Instrument(
        id=uuid4(),
        issuer_id=uuid4(),
        security_class="ordinary",
        kind="equity",
        quote_currency="USD",
        quote_unit="share",
        multiplier="1",
    )
    draft = MandateDraft(
        owner_id=uuid4(),
        expected_revision=0,
        effective=PERIOD,
        mandate=Mandate(
            residency="unknown",
            income_definition="unknown",
            source_validity_days=None,
            review_minutes=None,
            monthly_target_aud=None,
            monthly_ceiling_aud=None,
        ),
        accounts=(account,),
        restrictions=(),
        instruments=(security,),
        aliases=(
            AliasAssignment(
                id=uuid4(),
                namespace="ticker",
                venue="XNYS",
                value="SYN",
                instrument_id=security.id,
                effective=PERIOD,
            ),
        ),
    )
    onboard(db, draft)
    return ImportScope(
        owner_id=draft.owner_id,
        account_id=account.id,
        source_ref="statement",
        period=PERIOD,
        basis="trade_date",
        zone="America/New_York",
        issued=PERIOD.end,
        observed=datetime(2024, 2, 2, tzinfo=UTC),
        rights="fixture only",
        retain_until=None,
        parser_version="canonical/1",
        mapping_version="reviewed/1",
    )


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    directory = tmp_path / "blobs"
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(directory))
    return directory


@pytest.fixture
def scope(db):
    return setup(db)


def fill(identity="F1", **changes):
    return {
        "kind": "buy",
        "external_id": identity,
        "effective_date": "2024-01-10",
        "settlement_date": "2024-01-12",
        "instrument_ref": "XNYS:SYN",
        "quantity": "2.00",
        "currency": "USD",
        "gross": "-80",
        "fee": "1",
        "details_json": '{"price":"40"}',
    } | changes


def export(tmp_path, scope, *rows):
    path = tmp_path / f"{uuid4()}.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADER)
        writer.writeheader()
        for index, row in enumerate(rows, 2):
            writer.writerow(
                {
                    "account_ref": str(scope.account_id),
                    "source_ref": scope.source_ref,
                    "locator": f"line:{index}",
                    "group_ref": f"group-{index}",
                }
                | row
            )
    return path


def admit(db, path, scope):
    p = preview(db, path, scope)
    return approve(db, p.id, p.revision)


@pytest.fixture
def overlap_case(db, tmp_path, scope):
    initial = export(tmp_path, scope, fill(), fill("F2"))
    p = preview(db, initial, scope)
    later = scope.model_copy(
        update={
            "source_ref": "later",
            "period": Interval(start=date(2024, 1, 5), end=PERIOD.end),
        }
    )
    overlap = export(tmp_path, later, fill("F2", quantity="2"), fill())
    stale = preview(db, overlap, later)
    first = approve(db, p.id, p.revision)
    assert first.revision == 2
    assert approve(db, p.id, p.revision) == first == admit(db, initial, scope)
    assert preview(db, initial, scope) == p
    with pytest.raises(ValueError, match="stale") as rejected:
        approve(db, stale.id, stale.revision)
    with pytest.raises(ValueError, match="stale"):
        approve(db, stale.id, first.revision)
    second = admit(db, overlap, later)
    assert {row.match_id for row in second.corroborations} == {
        row.id for group in first.groups for row in group.rows
    }
    assert second.revision == 3
    conflict = admit(db, export(tmp_path, scope, fill(fee="2"), fill("")), scope)
    assert db.execute("SELECT revision FROM owner").fetchone() == (4,)
    assert approve(db, p.id, p.revision) == first
    with (
        pytest.raises(ValueError, match="stale"),
        next_revision(db, first.owner_id, first.revision),
    ):
        pytest.fail("stale post fence bypassed")
    counts = db.execute("SELECT count(*),count(DISTINCT id) FROM source_row").fetchone()
    tables = db.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename IN ('event','posting')"
    ).fetchall()
    return SimpleNamespace(
        fills=sum(len(g.rows) for g in first.groups),
        replayed_new=sum(len(g.rows) for g in second.groups),
        conflicts=sum(r.reason == "conflict" for r in conflict.quarantines),
        ambiguous=sum(r.reason == "ambiguous" for r in conflict.quarantines),
        rows_accounted=counts == (9, 9)
        and p.rows[0].status == "header"
        and len(second.corroborations) == 2,
        ledger_count=sum(
            db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for (name,) in tables
        ),
        stale_rejected=bool(rejected.value),
    )


def test_overlap(overlap_case):
    r = overlap_case
    assert (r.fills, r.replayed_new, r.conflicts, r.ambiguous) == (2, 0, 1, 1)
    assert r.rows_accounted and r.ledger_count == 0 and r.stale_rejected


def test_multiset_and_components(db, tmp_path, scope):
    first = admit(
        db, export(tmp_path, scope, fill(""), fill(""), fill("", fee="3")), scope
    )
    assert len(first.groups) == 3
    repeat = admit(db, export(tmp_path, scope, fill("", fee="3"), fill("")), scope)
    assert (
        not repeat.groups
        and repeat.corroborations[0].match_id == first.groups[2].rows[0].id
    )
    assert [r.reason for r in repeat.quarantines] == ["ambiguous"]
    split = admit(
        db,
        export(
            tmp_path,
            scope,
            *[
                fill(
                    "X",
                    fee="4",
                    details_json=json.dumps({"price": "40", "component": c}),
                )
                for c in ("a", "b", "b")
            ],
        ),
        scope,
    )
    assert len(split.groups) == 2 and len(split.corroborations) == 1
    assert split.corroborations[0].match_id == split.groups[1].rows[0].id


def test_no_id_controls_match_by_basis_and_tranche(db, tmp_path, scope):
    control = {"kind": "control", "effective_date": "2024-01-31"}
    cash = [
        control
        | {
            "currency": "AUD",
            "gross": "1000",
            "details_json": json.dumps(
                {"dimension": "cash", "basis": basis, "precision": 2}
            ),
        }
        for basis in ("settled", "trade_date", "available", "pending")
    ]
    awards = [
        control
        | {
            "instrument_ref": "XNYS:SYN",
            "quantity": "2",
            "details_json": json.dumps(
                {
                    "dimension": "award",
                    "basis": "settled",
                    "precision": 0,
                    "tranche": tranche,
                }
            ),
        }
        for tranche in ("T1", "T2")
    ]
    first = admit(db, export(tmp_path, scope, cash[0], awards[0]), scope)
    second = admit(db, export(tmp_path, scope, *cash[1:], awards[1]), scope)
    assert len(first.controls) == 2 and len(second.controls) == 4
    overlap = admit(
        db, export(tmp_path, scope, *cash[1:], awards[1], cash[0], awards[0]), scope
    )
    assert not overlap.controls and not overlap.quarantines
    assert [row.match_id for row in overlap.corroborations] == [
        row.id for row in second.controls + first.controls
    ]


def test_no_id_award_events_are_independent(db, tmp_path):
    scope = setup(db, "EquatePlus / Computershare")
    vest = {"plan": "P", "grant": "G", "tranche": "T", "action": "vest"}
    items = [
        {
            "kind": "award",
            "instrument_ref": "XNYS:SYN",
            "quantity": "2",
            "effective_date": "2024-01-10",
            "details_json": json.dumps(vest | change),
        }
        for change in (
            {},
            {"action": "delivery"},
            {"action": "release"},
            {"plan": "P2"},
            {"grant": "G2"},
            {"tranche": "T2"},
        )
    ]
    origins = []
    for item in items:
        batch = admit(db, export(tmp_path, scope, item), scope)
        assert len(batch.groups) == 1 and not batch.quarantines
        origins.append(batch.groups[0].rows[0].id)
    overlap = admit(db, export(tmp_path, scope, *items), scope)
    assert [row.match_id for row in overlap.corroborations] == origins


@pytest.mark.parametrize(
    "kind,details,change",
    [
        ("settlement", {"execution_ref": "F1"}, {"execution_ref": "F2"}),
        ("drp", {"distribution_ref": "D1"}, {"distribution_ref": "D2"}),
        (
            "fx",
            {
                "received_currency": "AUD",
                "received": "120",
                "rate": "1.5",
                "fee_included": False,
            },
            {"received": "124", "rate": "1.55"},
        ),
    ],
)
def test_no_id_linked_movements(db, tmp_path, scope, kind, details, change):
    item = fill("", kind=kind, settlement_date="", details_json=json.dumps(details))
    if kind != "drp":
        item.update(quantity="", instrument_ref="")
    other = item | {"details_json": json.dumps(details | change)}
    first = admit(db, export(tmp_path, scope, item), scope)
    overlap = admit(db, export(tmp_path, scope, other, item), scope)
    assert len(overlap.groups) == 1 and not overlap.quarantines
    assert overlap.corroborations[0].match_id == first.groups[0].rows[0].id


def test_conflicting_group_and_unresolved_alias(db, tmp_path, scope):
    path = export(
        tmp_path,
        scope,
        fill(),
        fill(fee="2"),
        fill("F2", instrument_ref="XNYS:ABSENT"),
        fill("F3", group_ref="group-4"),
        fill("F4", kind="opaque"),
        fill("F5", account_ref=str(uuid4())),
    )
    batch = admit(db, path, scope)
    assert not batch.groups
    assert [r.reason for r in batch.quarantines] == [
        "conflict",
        "conflict",
        "unresolved_alias",
        "blocked_group",
        "unsupported_kind",
        "wrong_scope",
    ]


@pytest.mark.parametrize(
    "provider,kind,details",
    [
        ("Pearler", "drp", {"distribution_ref": "D1"}),
        (
            "Moomoo Australia",
            "buy",
            {"price": "40", "executed_at": "2024-01-10T10:00:00-05:00"},
        ),
        (
            "EquatePlus / Computershare",
            "award",
            {"plan": "P", "grant": "G", "tranche": "T", "action": "vest"},
        ),
    ],
)
def test_reviewed_transcription(db, tmp_path, provider, kind, details):
    original = tmp_path / "original"
    original.write_bytes(b"synthetic page one")
    scope = setup(db, provider).model_copy(update={"original": original})
    item = fill(kind=kind, locator="page:1/item:1", details_json=json.dumps(details))
    if kind != "buy":
        item.update(settlement_date="", fee="0")
    if kind == "award":
        item.update(gross="", currency="", fee="")
    control = {
        "kind": "control",
        "locator": "page:1/item:2",
        "instrument_ref": "XNYS:SYN",
        "quantity": "2",
        "effective_date": "2024-01-31",
        "details_json": '{"dimension":"units","basis":"trade_date","precision":2}',
    }
    path = export(tmp_path, scope, item, control)
    batch = admit(db, path, scope)
    assert len(batch.groups) == len(batch.controls) == 1 and not batch.quarantines
    assert batch.original_digest == sha256(original.read_bytes()).hexdigest()
    assert batch.digest == sha256(path.read_bytes()).hexdigest()
    row = batch.groups[0].rows[0]
    assert (
        row.locator == "page:1/item:1"
        and row.data.kind == kind
        and str(row.data.quantity) == "2.00"
    )
    assert row.instrument_id == db.execute("SELECT id FROM instrument").fetchone()[0]
    assert batch.controls[0].data.details.precision == 2
    assert db.execute("SELECT count(*) FROM blob").fetchone() == (2,)
    assert (
        admit(db, export(tmp_path, scope, fill()), scope).quarantines[0].reason
        == "invalid_locator"
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"effective_date": "01/10/24"},
        {"effective_date": "20240110"},
        {"quantity": "0.0000000000000000001"},
        {"gross": "NaN"},
        {"gross": "100000000000000000000"},
        {"gross": "80"},
        {"fee": "-1"},
        {"fee": ""},
        {"currency": "usd"},
        {"details_json": '{"price":40.0}'},
        {"details_json": '{"price":"40","price":"41"}'},
        {"details_json": '{"other":"40"}'},
        {"details_json": '{"price":"40","executed_at":"2024-01-10T10:00:00"}'},
        {"locator": "page:1/item:1"},
    ],
)
def test_invalid_rows_not_admitted(db, tmp_path, scope, patch):
    batch = admit(db, export(tmp_path, scope, fill(**patch)), scope)
    assert not batch.groups and len(batch.quarantines) == 1


def test_rejected_files_are_visible(db, tmp_path, scope):
    header = export(tmp_path, scope).read_bytes()
    for data, reason in [
        (b"\xff", "encoding"),
        (b"wrong,header\n", "header"),
        (header + b"one,two\n", "truncated"),
        (header + b'"open', "truncated"),
    ]:
        path = tmp_path / "bad.csv"
        path.write_bytes(data)
        p = preview(db, path, scope)
        assert p.rows[-1].status == "error" and p.rows[-1].reason == reason
        assert p.rows[-1].fingerprint
        with pytest.raises(ValueError, match="rejected"):
            approve(db, p.id, p.revision)
    with pytest.raises(ValidationError):
        preview(db, path, scope.model_copy(update={"parser_version": "unknown"}))
    assert db.execute("SELECT revision FROM owner").fetchone() == (1,)
    assert not admit(db, export(tmp_path, scope), scope).groups


def test_verified_publication_and_corruption(db, tmp_path, scope, root, monkeypatch):
    path = export(tmp_path, scope, fill())

    def interrupt(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(evidence.os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            preview(db, path, scope)
    assert not list(root.iterdir())
    assert db.execute("SELECT count(*) FROM blob").fetchone() == (0,)
    p = preview(db, path, scope)
    stored = root / p.digest
    assert stored.read_bytes() == path.read_bytes()
    assert stored.stat().st_mode & 0o077 == root.stat().st_mode & 0o077 == 0
    stored.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="integrity"):
        approve(db, p.id, p.revision)
    with pytest.raises(ValueError, match="integrity"):
        preview(db, path, scope)
    assert db.execute("SELECT revision FROM owner").fetchone() == (1,)


def test_changed_transcription_of_same_item_requires_review(db, tmp_path, scope):
    original = tmp_path / "original"
    original.write_bytes(b"one original")
    scope = scope.model_copy(update={"original": original})
    first = fill("", locator="page:1/item:1")
    admit(db, export(tmp_path, scope, first), scope)
    changed = admit(db, export(tmp_path, scope, first | {"fee": "9"}), scope)
    assert not changed.groups and changed.quarantines[0].reason == "conflict"


def test_corroborating_citation_retains_origin_and_rejects_changes(db, tmp_path, scope):
    source = admit(db, export(tmp_path, scope, fill()), scope)
    origin = source.groups[0].rows[0].id
    original = tmp_path / "original"
    original.write_bytes(b"synthetic confirmation")
    scope = scope.model_copy(update={"original": original})
    item = fill(locator="page:1/item:1")
    cited = admit(db, export(tmp_path, scope, item), scope)
    assert cited.corroborations[0].match_id == origin
    repeat = admit(db, export(tmp_path, scope, item | {"group_ref": "again"}), scope)
    assert repeat.corroborations[0].match_id == origin
    changed = item | {"external_id": "", "fee": "9"}
    conflict = admit(db, export(tmp_path, scope, changed), scope)
    assert not conflict.groups and conflict.quarantines[0].reason == "conflict"


def test_quarantine_blocks_dependent_groups(db, tmp_path, scope):
    batch = admit(
        db,
        export(
            tmp_path,
            scope,
            fill("A"),
            fill("B", group_ref="group-2", fee="-1"),
            fill("A"),
            fill("C", group_ref="group-4"),
            fill("C"),
            fill("D", group_ref="group-6"),
        ),
        scope,
    )
    assert not batch.groups and not batch.corroborations
    assert len(batch.quarantines) == 6


def test_expired_bytes_and_pending_approval(db, tmp_path, scope, root):
    p = preview(db, export(tmp_path, scope, fill()), scope)
    db.execute("UPDATE blob SET retain_until = CURRENT_DATE - 1")
    assert evidence.expire(db) == 1
    assert not (root / p.digest).exists()
    assert evidence.expire(db) == 0
    assert db.execute("SELECT count(*) FROM source_row").fetchone() == (2,)
    with pytest.raises(ValueError, match="unavailable"):
        approve(db, p.id, p.revision)


def test_malformed_detail_or_group_is_quarantined(db, tmp_path, scope):
    for patch in (
        {"fee": "1_0"},
        {"details_json": '{"price":" 40"}'},
        {"details_json": r'{"price":"40","reference":"\u0000"}'},
        {"group_ref": "bad\nref"},
    ):
        batch = admit(db, export(tmp_path, scope, fill(**patch)), scope)
        assert not batch.groups and len(batch.quarantines) == 1


def test_approval_race_is_idempotent(db, connect_db, tmp_path, scope):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    p = preview(db, export(tmp_path, scope, fill()), scope)
    barrier = Barrier(2, timeout=5)

    def race():
        with connect_db() as worker:
            barrier.wait()
            return approve(worker, p.id, p.revision)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(race) for _ in range(2)]
        assert first.result() == second.result()
    assert db.execute("SELECT revision FROM owner").fetchone() == (2,)
    assert db.execute("SELECT count(*) FROM import_approval").fetchone() == (1,)


def test_exact_minimum_scale_and_cash_templates(db, tmp_path, scope):
    cash = {"effective_date": "2024-01-10", "currency": "AUD", "details_json": "{}"}
    path = export(
        tmp_path,
        scope,
        cash | {"kind": "deposit", "gross": "151"},
        cash
        | {
            "kind": "fx",
            "gross": "-151",
            "fee": "1",
            "details_json": '{"received_currency":"USD","received":"100","rate":"1.5","fee_included":true}',
        },
        fill(fee="0.000000000000000001"),
        cash
        | {
            "kind": "settlement",
            "gross": "-81",
            "currency": "USD",
            "effective_date": "2024-01-12",
            "details_json": '{"execution_ref":"F1"}',
        },
        cash
        | {
            "kind": "control",
            "gross": "0",
            "details_json": '{"dimension":"cash","basis":"settled","precision":2}',
        },
    )
    batch = admit(db, path, scope)
    assert [g.rows[0].data.kind for g in batch.groups] == [
        "deposit",
        "fx",
        "buy",
        "settlement",
    ]
    assert format(batch.groups[2].rows[0].data.fee, "f") == "0.000000000000000001"
    assert batch.controls[0].data.currency == "AUD"


def test_version_comparison_never_rebooks(db, tmp_path, scope):
    path = export(tmp_path, scope, fill())
    admit(db, path, scope)
    # Emulate a restored historical capture; no legacy parser is enabled.
    db.execute("UPDATE capture SET parser_version='canonical/0'")
    compared = admit(db, path, scope)
    assert not compared.groups
    assert compared.quarantines[0].reason == "version_comparison"
    assert db.execute("SELECT count(*) FROM blob").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM capture").fetchone() == (2,)


def test_missing_evidence_root_is_rejected(db, tmp_path, scope, monkeypatch):
    monkeypatch.delenv("DESK_EVIDENCE_ROOT")
    with pytest.raises(ValueError, match="private evidence directory required"):
        preview(db, export(tmp_path, scope, fill()), scope)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE document SET basis='invalid'",
        "UPDATE document SET original_digest=digest",
    ],
)
def test_document_constraints(db, tmp_path, scope, statement):
    preview(db, export(tmp_path, scope, fill()), scope)
    with pytest.raises(CheckViolation):
        db.execute(statement)


def test_original_must_contain_evidence(db, tmp_path, scope):
    original = tmp_path / "empty"
    original.touch()
    scope = scope.model_copy(update={"original": original})
    with pytest.raises(ValueError, match="original"):
        preview(db, export(tmp_path, scope, fill(locator="page:1/item:1")), scope)
    assert not db.execute("SELECT id FROM capture").fetchall()


@pytest.mark.parametrize(
    "operation", ["store", "verify", "preview", "approve", "expire"]
)
def test_retention_is_utc_even_on_direct_calls(db, tmp_path, scope, root, operation):
    with db.transaction():
        utc = db.execute("SELECT now() AT TIME ZONE 'UTC'").fetchone()[0]
        path = export(tmp_path, scope, fill())
        if operation == "approve":
            p = preview(db, path, scope)
        if utc.hour < 10:
            db.execute("SET LOCAL TIME ZONE 'Pacific/Pago_Pago'")
        else:
            db.execute("SET LOCAL TIME ZONE 'Pacific/Kiritimati'")
        local = db.execute("SELECT CURRENT_DATE").fetchone()[0]
        assert local != utc.date()
        deadline = min(local, utc.date())
        expired = deadline < utc.date()
        if operation == "approve":
            db.execute("UPDATE blob SET retain_until=%s", (deadline,))
        elif operation != "preview":
            digest = evidence.store(db, path.read_bytes(), None)
            db.execute("UPDATE blob SET retain_until=%s", (deadline,))
        if operation == "expire":
            assert evidence.expire(db) == int(expired)
            assert (root / digest).exists() != expired
            return

        def invoke():
            if operation == "store":
                return evidence.store(db, path.read_bytes(), None)
            if operation == "verify":
                return evidence.verify(db, digest)
            if operation == "preview":
                return preview(
                    db, path, scope.model_copy(update={"retain_until": deadline})
                )
            return approve(db, p.id, p.revision)

        if expired:
            with pytest.raises(ValueError, match="unavailable|expired"):
                invoke()
        else:
            invoke()


@pytest.mark.parametrize("existing", [False, True])
def test_expired_store_preserves_bytes_and_metadata(db, root, existing):
    data = b"synthetic expired store"
    today, yesterday = db.execute(
        "SELECT d, d - 1 FROM (SELECT (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date AS d) dates"
    ).fetchone()
    if existing:
        digest = evidence.store(db, data, today)
    with pytest.raises(ValueError, match="expired"):
        evidence.store(db, data, yesterday)
    assert db.execute("SELECT digest, retain_until FROM blob").fetchall() == (
        [(digest, today)] if existing else []
    )
    assert {p.name: p.read_bytes() for p in root.glob("*")} == (
        {digest: data} if existing else {}
    )
