import csv
import json
import os
import stat
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from desk.db import Cut
from desk.imports import HEADER, ImportScope, approve, preview
from desk.journal import post, replay
from desk.reports import report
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

FY = "2024-25"
PERIOD = {"start": "2024-07-01", "end": "2025-07-01"}


def row(
    kind,
    ref,
    day,
    gross=None,
    quantity=None,
    *,
    fee=None,
    currency="AUD",
    instrument="XASX:SYN",
    **details,
):
    return {
        "kind": kind,
        "external_id": ref,
        "effective_date": day,
        "gross": gross,
        "quantity": quantity,
        "currency": currency if gross is not None else None,
        "instrument_ref": instrument,
        "fee": fee,
        "group_ref": ref,
        "details_json": json.dumps(details),
    }


@pytest.fixture
def ledger(db, tmp_path, monkeypatch):
    root = tmp_path / "blobs"
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(root))
    period = Interval(start=date(2023, 1, 1), end=date(2027, 1, 1))
    owner = uuid4()
    a = Account(
        id=uuid4(),
        provider="fixture",
        entity="fixture",
        product="fixture",
        private_key=uuid4(),
        masked_label="private label",
        mode="real",
        kind="native",
        coverage=period,
        exclusion_reason=None,
        ownership=Ownership(
            status="verified_sole", effective=period, evidence_id=uuid4(), share="1"
        ),
    )
    b = a.model_copy(update={"id": uuid4(), "private_key": uuid4()})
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
    onboard(
        db,
        MandateDraft(
            owner_id=owner,
            expected_revision=0,
            effective=period,
            accounts=(a, b),
            restrictions=(),
            instruments=(security, foreign),
            mandate=Mandate(
                residency="unknown",
                income_definition="unknown",
                source_validity_days=3,
                review_minutes=None,
                monthly_target_aud=None,
                monthly_ceiling_aud=None,
            ),
            aliases=tuple(
                AliasAssignment(
                    id=uuid4(),
                    namespace="ticker",
                    venue=venue,
                    value="SYN",
                    instrument_id=i.id,
                    effective=period,
                )
                for venue, i in (("XASX", security), ("XNYS", foreign))
            ),
        ),
    )

    def record(
        *rows, account=a, original=b"synthetic original", zone="Australia/Sydney"
    ):
        path = tmp_path / "canonical.csv"
        source = tmp_path / "original"
        source.write_bytes(original)
        scope = ImportScope(
            owner_id=owner,
            account_id=account.id,
            source_ref=str(uuid4()),
            period=period,
            basis="trade_date",
            zone=zone,
            issued=period.end,
            observed=datetime(2027, 1, 1, tzinfo=UTC),
            rights="synthetic",
            retain_until=None,
            parser_version="canonical/1",
            mapping_version="reviewed/1",
            original=source,
        )
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, HEADER.split(","))
            writer.writeheader()
            for index, item in enumerate(rows, 1):
                writer.writerow(
                    {
                        "account_ref": account.id,
                        "source_ref": scope.source_ref,
                        "locator": f"page:1/item:{index}",
                    }
                    | item
                )
        p = preview(db, path, scope)
        batch = approve(db, p.id, p.revision)
        assert not batch.quarantines
        post(db, batch, batch.revision)
        return batch

    def snapshot(instant="2025-08-20T00:00:00Z", accounts=(a,)):
        revision = db.execute("SELECT revision FROM owner").fetchone()[0]
        return report(
            db,
            Cut(
                as_of=datetime.fromisoformat(instant),
                known_revision=revision,
                scope=tuple(x.id for x in accounts),
            ),
        )

    return SimpleNamespace(
        owner=owner,
        a=a,
        b=b,
        record=record,
        snapshot=snapshot,
        root=root,
        path=tmp_path / "export",
    )


def annual(n, value, previous=None):
    return row(
        "classification",
        n,
        "2025-07-22",
        value,
        authority="private authority",
        component="return_of_capital",
        allocation_ref="dist",
        period=PERIOD,
        supersedes=previous,
    )


def read(path, name="actuals.json"):
    return json.loads((path / name).read_bytes())


@pytest.fixture
def handoff_case(db, ledger):
    r = ledger
    r.record(
        row("buy", "lot", "2024-05-01", "-30", "3", fee="0", price="10"),
        row("split", "split", "2024-07-03", numerator="2", denominator="1"),
        row(
            "distribution", "dist", "2024-08-03", "10.00", withheld="2.00", franking="1"
        ),
        row(
            "sell",
            "sale",
            "2024-08-05",
            "20",
            "-2",
            fee="1",
            price="10",
            parcel_ref="lot",
        ),
        row(
            "award",
            "delivered",
            "2024-08-06",
            "10",
            "1",
            plan="private plan",
            grant="<script>",
            tranche="private tranche",
            action="delivery",
            restriction="restricted",
            ess_ref="private ess",
        ),
        row(
            "basis_adjustment",
            "adj",
            "2024-07-05",
            "3",
            authority="private authority",
            period=PERIOD,
            allocation_ref="lot",
        ),
    )
    r.record(annual("first", "1"), original=b"annual")
    old = r.snapshot()
    r.record(annual("next", "2", "first"), original=b"amendment")
    r.record(
        row("deposit", "later", "2025-07-10", "999", instrument=None), original=b"later"
    )
    current = r.snapshot()
    from desk.exchange import export_actuals, verify_bundle

    before = replay(db, current.cut).digest
    first = export_actuals(db, current, FY, r.path)
    again = r.path.with_name("again")
    second = export_actuals(db, current, FY, again)
    assert first == verify_bundle(r.path, r.owner, FY)
    assert {p.name: p.read_bytes() for p in r.path.iterdir()} == {
        p.name: p.read_bytes() for p in again.iterdir()
    }
    actuals = read(r.path)
    return SimpleNamespace(
        first_id=first.content_id,
        second_id=second.content_id,
        before=before,
        after=replay(db, current.cut).digest,
        copies=[p for p in r.path.iterdir() if not p.suffix],
        unsupported_year_estimate=actuals["tax_estimate"],
        gaps_visible="ess_basis_unknown" in (r.path / "review.html").read_text(),
        old=old,
        current=current,
        actuals=actuals,
    )


def test_handoff(handoff_case):
    r = handoff_case
    assert r.first_id == r.second_id and r.before == r.after
    assert r.copies == [] and r.unsupported_year_estimate is None and r.gaps_visible


def test_revision_and_parcel_evidence(db, ledger, handoff_case):
    from desk.exchange import export_actuals

    a = handoff_case.actuals
    by_kind = {e["kind"]: e for e in a["events"]}
    assert by_kind["buy"]["group"] == "prior_context" and "deposit" not in by_kind
    assert by_kind["sell"]["quantity"] == "-2" and by_kind["sell"]["gross_aud"] == "20"
    assert (
        a["sales"][0]["basis_aud"] == "11"
        and a["sales"][0]["lot_id"] == by_kind["buy"]["logical_id"]
    )
    assert by_kind["basis_adjustment"]["linked_id"] == by_kind["buy"]["logical_id"]
    assert (
        by_kind["award"]["award"]["ess_ref"]
        and by_kind["award"]["award"]["restriction"] == "restricted"
    )
    assert len([e for e in a["events"] if e["kind"] == "classification"]) == 1
    amendment = by_kind["classification"]
    assert amendment["annual"]["component"] == "return_of_capital"
    assert (amendment["group"], amendment["gross"], amendment["version"]) == (
        "annual_context",
        "2",
        2,
    )
    assert (
        amendment["linked_id"] == by_kind["distribution"]["logical_id"]
        and len(amendment["sources"]) == 2
    )
    old = ledger.path.with_name("old")
    export_actuals(db, handoff_case.old, FY, old)
    first = next(e for e in read(old)["events"] if e["kind"] == "classification")
    assert (
        first["gross"] == "1"
        and first["logical_id"] == amendment["logical_id"]
        and amendment["supersedes"] == first["id"]
    )
    assert [(c["currency"], c["settled"], c["unsettled"]) for c in a["controls"]] == [
        ("AUD", "8.00", "19")
    ]
    for p in ledger.path.iterdir():
        assert b"private " not in p.read_bytes() and b"<script>" not in p.read_bytes()


def test_prior_amma_is_not_activity_in_issue_year(db, ledger, handoff_case):
    from desk.exchange import export_actuals

    for name, snapshot in (
        ("old", handoff_case.old),
        ("current", handoff_case.current),
    ):
        path = ledger.path.with_name(name)
        manifest = export_actuals(db, snapshot, "2025-26", path)
        events = read(path)["events"]
        assert not {"classification", "distribution"} & {e["kind"] for e in events}
        assert [e["kind"] for e in events if e["group"] == "fy"] == (
            [] if name == "old" else ["deposit"]
        )
        assert ("no_fy_activity" in manifest.gaps) == (name == "old")


def test_classification_scope_follows_payment_not_issue_date(db, ledger):
    from desk.exchange import Actuals, _check, export_actuals

    ledger.record(row("distribution", "dist", "2024-08-03", "10", withheld="2"))
    ledger.record(
        annual("first", "1") | {"effective_date": "2025-06-15"}, original=b"annual"
    )
    m = export_actuals(db, ledger.snapshot(), FY, ledger.path)
    a = read(ledger.path)
    payment, statement = a["events"]
    assert statement["group"] == "annual_context"
    statement["group"] = "fy"
    with pytest.raises(ValueError, match="invalid scope"):
        _check(m, Actuals.model_validate_json(canonical(a)))
    statement["group"] = "annual_context"
    statement["annual"]["start"] = "2024-06-01"
    payment.update(group="prior_context", effective_date="2024-06-15")
    a["controls"] = []
    m = m.model_copy(update={"gaps": (*m.gaps, "no_fy_activity")})
    with pytest.raises(ValueError, match="invalid scope"):
        _check(m, Actuals.model_validate_json(canonical(a)))


def test_partial_year_and_offline_review(db, ledger):
    from desk.exchange import export_actuals

    ledger.record(
        row(
            "dividend",
            "div",
            "2024-08-03",
            "10",
            currency="USD",
            instrument="XNYS:SYN",
            withheld="2",
        )
    )
    m = export_actuals(db, ledger.snapshot("2024-09-01T00:00:00Z"), FY, ledger.path)
    assert "partial_year" in m.gaps
    (e,) = read(ledger.path)["events"]
    assert e["gross_aud"] is None and e["aud_reason"] == "dated_fx_missing"
    page = (ledger.path / "review.html").read_text().lower()
    for needle in (
        "partial_year",
        "usd",
        "reacquisition",
        "investor",
        "unsupported",
        "@media print",
        "default-src 'none'",
    ):
        assert needle in page
    for needle in ("http:", "https:", "<script", "tax payable", "<iframe", "<form"):
        assert needle not in page


def test_rollover_and_fy_inventory(db, ledger):
    from desk.exchange import export_actuals

    ledger.record(
        row(
            "buy",
            "late",
            "2025-06-30",
            "-10",
            "1",
            fee="0",
            price="10",
            currency="USD",
            instrument="XNYS:SYN",
            executed_at="2025-06-30T15:30:00-04:00",
        ),
        row(
            "dividend",
            "date",
            "2025-06-30",
            "2",
            currency="USD",
            instrument="XNYS:SYN",
            withheld="0",
        ),
        zone="America/New_York",
    )
    for fy in (FY, "2025-26"):
        path = ledger.path.with_name(fy)
        m = export_actuals(db, ledger.snapshot(), fy, path)
        a = read(path)
        assert len(a["events"]) == 2 and {e["group"] for e in a["events"]} == {
            "boundary_context"
        }
        assert "boundary_uncertain" in m.gaps and not a["controls"]
        assert len(a["lots"]) == (0 if fy == FY else 1)


@pytest.fixture
def simple(db, ledger):
    r = ledger
    r.batch = r.record(row("deposit", "cash", "2024-07-08", "10", instrument=None))
    r.current = r.snapshot()
    from desk.exchange import export_actuals

    export_actuals(db, r.current, FY, r.path)
    return r


def test_approved_copies_and_unavailable(db, simple):
    from desk.exchange import export_actuals, verify_bundle

    r = simple
    digest = r.batch.original_digest
    for bad in (r.batch.digest, "0" * 64, "../original"):
        with pytest.raises(ValueError):
            export_actuals(db, r.current, FY, r.path.with_name("bad"), (bad,))
    dest = r.path.with_name("approved")
    export_actuals(db, r.current, FY, dest, (digest,))
    assert (dest / digest).read_bytes() == b"synthetic original"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in dest.iterdir())
    (dest / digest).write_bytes(b"changed")
    with pytest.raises(ValueError):
        verify_bundle(dest, r.owner, FY)
    (r.root / digest).unlink()
    with pytest.raises(ValueError):
        export_actuals(db, r.current, FY, r.path.with_name("lost"), (digest,))
    assert not r.path.with_name("lost").exists()
    missing = export_actuals(db, r.current, FY, r.path.with_name("index"))
    assert "evidence_unavailable" in missing.gaps


def test_mixed_scope_original_not_approved(db, simple):
    from desk.exchange import export_actuals

    r = simple
    r.record(row("deposit", "other", "2024-07-08", "4", instrument=None), account=r.b)
    with pytest.raises(ValueError):
        export_actuals(
            db, r.snapshot(), FY, r.path.with_name("mixed"), (r.batch.original_digest,)
        )


def test_paths_scope_and_report(db, simple):
    from desk.exchange import export_actuals, verify_bundle

    r = simple
    for owner, fy in ((uuid4(), FY), (r.owner, "2023-24"), (r.owner, "2024-26")):
        with pytest.raises(ValueError):
            verify_bundle(r.path, owner, fy)
    link = r.path.with_name("link")
    link.symlink_to(r.path, target_is_directory=True)
    for path in (link, link / "escape", r.path, r.path / ".." / "other"):
        with pytest.raises(ValueError):
            export_actuals(db, r.current, FY, path)
    with pytest.raises(ValueError):
        verify_bundle(link, r.owner, FY)
    with pytest.raises(ValueError):
        export_actuals(
            db,
            r.current.model_copy(update={"owner_id": uuid4()}),
            FY,
            r.path.with_name("wrong"),
        )
    target = r.path / "actuals.json"
    target.rename(r.path.with_name("outside"))
    target.symlink_to(r.path.with_name("outside"))
    with pytest.raises(ValueError):
        verify_bundle(r.path, r.owner, FY)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@pytest.mark.parametrize(
    "damage",
    [
        "extra",
        "tamper",
        "schema",
        "escape",
        "duplicate",
        "hypothetical",
        "unapproved",
        "float",
        "enum",
        "unbalanced",
        "orphan",
        "duplicate_event",
        "wrong_book",
        "invalid_zone",
        "wrong_locator",
        "unexpected_rate",
        "total",
        "html",
    ],
)
def test_verify_rejects_damage_even_with_recomputed_hashes(simple, damage):
    from desk.exchange import verify_bundle

    path = simple.path
    m = read(path, "manifest.json")
    a = read(path)
    event = a["events"][0]
    if damage == "extra":
        (path / "extra").write_bytes(b"unexpected")
    elif damage == "tamper":
        (path / "actuals.json").write_bytes(b"{}")
    elif damage == "schema":
        m["schema"] = "desk.scenario/1"
    elif damage == "escape":
        m["files"][0]["name"] = "../actuals.json"
    elif damage == "unapproved":
        blob = b"unrelated original"
        name = sha256(blob).hexdigest()
        (path / name).write_bytes(blob)
        (path / name).chmod(0o600)
        m["files"].append({"name": name, "size": len(blob), "sha256": name})
    else:
        if damage == "hypothetical":
            event["scenario_id"] = str(uuid4())
        if damage == "float":
            event["gross"] = 10.0
        if damage == "enum":
            event["kind"] = "proposed"
        if damage == "unbalanced":
            event["legs"][0]["delta"] = "2"
        if damage == "orphan":
            event["sources"][0] = str(uuid4())
        if damage == "wrong_book":
            event["legs"][1]["compartment"] = "memo"
        if damage == "invalid_zone":
            event["zone"] = "Some/Imaginary"
        if damage == "wrong_locator":
            a["sources"][0]["locator"] = "line:7"
        if damage == "unexpected_rate":
            event["reporting_fx"] = {
                "aud_per_unit": "1",
                "effective_at": m["as_of"],
                "source_id": event["id"],
                "digest": m["report_digest"],
                "available": False,
            }
        if damage == "duplicate_event":
            a["events"].append(event)
        if damage == "total":
            a["controls"][0]["settled"] = "9"
        data = canonical(a)
        name = "actuals.json"
        if damage == "duplicate":
            data = data.replace(b'"gross":', b'"gross":"10","gross":', 1)
        if damage == "html":
            name, data = "review.html", b"<script>bad()</script>"
        (path / name).write_bytes(data)
        next(f for f in m["files"] if f["name"] == name).update(
            size=len(data), sha256=sha256(data).hexdigest()
        )
    m.pop("content_id")
    m["content_id"] = sha256(canonical(m)).hexdigest()
    (path / "manifest.json").write_bytes(canonical(m))
    with pytest.raises(ValueError):
        verify_bundle(path, simple.owner, FY)


def test_direct_drp_and_transfer_context(db, ledger):
    from desk.exchange import export_actuals

    r = ledger
    r.record(
        row("distribution", "dist", "2024-05-01", "10", withheld="2"),
        row(
            "drp",
            "reinvest",
            "2024-05-01",
            "-7",
            "2",
            fee="0",
            distribution_ref="dist",
            direct=True,
        ),
        row(
            "transfer",
            "sent",
            "2024-07-01",
            quantity="-2",
            reference="move",
            counterparty_ref=str(r.b.id),
            parcel_ref="reinvest",
        ),
        row("deposit", "other", "2024-07-02", "999", instrument=None),
    )
    r.record(
        row(
            "transfer",
            "received",
            "2024-07-02",
            quantity="2",
            reference="move",
            counterparty_ref=str(r.a.id),
        ),
        account=r.b,
        original=b"broker",
    )
    export_actuals(db, r.snapshot(accounts=(r.b,)), FY, r.path)
    a = read(r.path)
    assert sorted(e["kind"] for e in a["events"] if e["group"] == "origin_context") == [
        "distribution",
        "drp",
        "transfer",
    ]
    assert len(a["lots"]) == 1 and a["lots"][0]["basis_aud"] == "7"
    assert not a["controls"] and "999" not in [e["gross"] for e in a["events"]]
    assert len(a["lots"][0]["lineage"]) == 4


def test_no_unrelated_same_account_original(db, ledger):
    from desk.exchange import export_actuals

    r = ledger
    batch = r.record(
        row("deposit", "fy", "2024-07-01", "20", instrument=None),
        row("deposit", "later", "2025-07-04", "15", instrument=None),
    )
    with pytest.raises(ValueError):
        export_actuals(db, r.snapshot(), FY, r.path, (batch.original_digest,))
    assert not r.path.exists()


def test_fx_settlement_and_unresolved_sale(db, ledger):
    from desk.exchange import export_actuals

    r = ledger
    r.record(
        row(
            "fx",
            "convert",
            "2024-07-03",
            "-151",
            instrument=None,
            fee="1",
            received_currency="USD",
            received="100",
            rate="1.5",
            fee_included=True,
        ),
        row(
            "buy",
            "lot",
            "2024-07-04",
            "-80",
            "2",
            price="40",
            fee="1",
            instrument="XNYS:SYN",
            currency="USD",
        )
        | {"settlement_date": "2024-07-05"},
        row(
            "settlement",
            "settled",
            "2024-07-05",
            "-81",
            instrument=None,
            currency="USD",
            execution_ref="lot",
        ),
        row(
            "sell",
            "sale",
            "2024-07-06",
            "50",
            "-1",
            fee="1",
            price="50",
            instrument="XNYS:SYN",
            currency="USD",
        ),
    )
    m = export_actuals(db, r.snapshot(), FY, r.path)
    a = read(r.path)
    assert "selection_missing" in m.gaps
    assert a["unresolved"][0]["units"] == "1" and a["sales"][0]["lot_id"] is None
    assert a["events"][0]["transaction_fx"]["rate"] == "1.5"
    assert [
        (c["currency"], c["settled"], c["unsettled"], c["expenses"])
        for c in a["controls"]
    ] == [("AUD", "-151", "0", "1"), ("USD", "19", "49", "2")]


def test_close_excludes_next_midnight_and_keeps_date_only(db, ledger):
    from desk.exchange import export_actuals

    r = ledger
    r.record(
        row("buy", "last", "2025-06-30", "-10", "1", fee="0", price="10"),
        row(
            "sell",
            "next",
            "2025-07-01",
            "10",
            "-1",
            fee="0",
            price="10",
            executed_at="2025-07-01T00:00:00+10:00",
            parcel_ref="last",
        ),
    )
    export_actuals(db, r.snapshot(), FY, r.path)
    a = read(r.path)
    assert a["lots"][0]["units"] == "1" and not a["sales"]
    assert [e["kind"] for e in a["events"]] == ["buy"]


def test_publication_syncs_parent_after_rename(db, simple, monkeypatch):
    from desk.exchange import export_actuals

    dest = simple.path.with_name("durable")
    fsync = os.fsync
    synced = []

    def observe(fd):
        if os.path.samestat(os.fstat(fd), dest.parent.stat()):
            synced.append(dest.is_dir())
        fsync(fd)

    monkeypatch.setattr(os, "fsync", observe)
    export_actuals(db, simple.current, FY, dest)
    assert synced == [True]


def test_failed_publication_preserves_existing_directory(db, simple, monkeypatch):
    from desk import exchange

    r = simple
    dest = r.path.with_name("race")
    publish = exchange._publish

    def racing_publish(*args):
        dest.mkdir(mode=0o700)
        publish(*args)

    monkeypatch.setattr(exchange, "_publish", racing_publish)
    with pytest.raises(ValueError):
        exchange.export_actuals(db, r.current, FY, dest)
    assert (
        dest.is_dir()
        and not list(dest.iterdir())
        and not list(dest.parent.glob(".handoff-*"))
    )


def test_dated_fx_evidence(db, ledger):
    from desk.exchange import export_actuals
    from desk.valuation import FX, record_marks

    r = ledger
    batch = r.record(
        row(
            "dividend",
            "dist",
            "2024-07-03",
            "10",
            currency="USD",
            instrument="XNYS:SYN",
            withheld="2",
        )
    )
    r.record(
        row(
            "control",
            "end",
            "2024-07-09",
            "8",
            currency="USD",
            instrument=None,
            basis="trade_date",
            dimension="cash",
            cut="2024-07-10T00:00:00+10:00",
            precision=2,
        ),
        original=b"closing",
    )
    at = datetime(2024, 7, 2, tzinfo=UTC)
    mark = FX(
        digest=batch.original_digest,
        locator="private locator",
        source="private source",
        licence="fixture",
        effective_at=at,
        available_at=at,
        valid_until=datetime(2024, 8, 1, tzinfo=UTC),
        currency="USD",
        aud_per_unit="1.51",
    )
    record_marks(
        db, r.owner, db.execute("SELECT revision FROM owner").fetchone()[0], (mark,)
    )
    current = r.snapshot("2024-07-09T14:00:00Z")
    export_actuals(db, current, FY, r.path)
    (event,) = read(r.path)["events"]
    assert event["gross_aud"] == "15.10" and event["aud_reason"] is None
    assert event["reporting_fx"] == {
        "effective_at": "2024-07-02T00:00:00Z",
        "source_id": str(mark.id),
        "digest": batch.original_digest,
        "available": True,
        "aud_per_unit": "1.51",
    }
    assert b"private" not in (r.path / "actuals.json").read_bytes()


def test_documented_schemas_and_examples():
    from desk.exchange import Actuals, Manifest

    text = (Path(__file__).parents[1] / "docs/evidence-v1.md").read_text()
    blocks = [
        json.loads(chunk.split("```")[0]) for chunk in text.split("```json\n")[1:]
    ]
    for cls, schema, example in zip(
        (Manifest, Actuals), blocks[:2], blocks[2:], strict=True
    ):
        assert schema == cls.model_json_schema(mode="serialization")
        assert (
            cls.model_validate_json(canonical(example)).model_dump(mode="json")
            == example
        )
        for record in (schema, *schema["$defs"].values()):
            assert record["additionalProperties"] is False
            assert set(record["required"]) == set(record["properties"])


def test_unmatched_transfer_is_evidence_not_cash(db, ledger):
    from desk.exchange import export_actuals

    r = ledger
    r.record(
        row("deposit", "in", "2024-08-01", "15", instrument=None),
        row(
            "transfer",
            "out",
            "2024-08-02",
            "-5",
            instrument=None,
            reference="one-sided",
            counterparty_ref=str(r.b.id),
        ),
    )
    m = export_actuals(db, r.snapshot(), FY, r.path)
    a = read(r.path)
    assert "transfer_unmatched" in m.gaps
    assert a["events"][1]["gross"] == "-5"
    assert a["controls"][0]["settled"] == "15"


def test_unmatched_receipt_is_not_a_basis_origin(db, ledger):
    from desk.exchange import export_actuals

    ledger.record(
        row("buy", "lot", "2024-07-03", "-30", "3", fee="0", price="10"),
        original=b"purchase",
    )
    ledger.record(
        row(
            "transfer",
            "lot",
            "2024-07-04",
            quantity="1",
            reference="unpaired",
            counterparty_ref=str(ledger.b.id),
        ),
        row(
            "basis_adjustment",
            "adj",
            "2024-07-05",
            "3",
            authority="fixture",
            period=PERIOD,
            allocation_ref="lot",
        ),
    )
    m = export_actuals(db, ledger.snapshot(), FY, ledger.path)
    a = read(ledger.path)
    buy, receipt, adjustment = a["events"]
    assert "transfer_unmatched" in m.gaps and receipt["linked_id"] is None
    assert adjustment["linked_id"] == buy["logical_id"]
    assert a["lots"][0]["basis_aud"] == "33"


def test_partial_year_dated_fx_for_unverified_income_drp_and_delivery(db, ledger):
    from desk.exchange import export_actuals
    from desk.valuation import FX, record_marks

    usd = {"currency": "USD", "instrument": "XNYS:SYN"}
    batch = ledger.record(
        row("distribution", "dist", "2024-07-03", "10", withheld="2", **usd),
        row(
            "drp",
            "reinvest",
            "2024-07-03",
            "-8",
            "2",
            fee="0",
            distribution_ref="dist",
            direct=True,
            **usd,
        ),
        row(
            "award",
            "delivery",
            "2024-07-05",
            "20",
            "1",
            plan="plan",
            grant="grant",
            tranche="tranche",
            action="delivery",
            restriction="restricted",
            **usd,
        ),
        row("withdrawal", "out", "2024-07-08", "-1", currency="USD", instrument=None),
    )

    def fx(day, rate, published):
        return FX(
            digest=batch.original_digest,
            locator="fixture",
            source="fixture",
            licence="fixture",
            effective_at=datetime(2024, 7, day, tzinfo=UTC),
            available_at=datetime(2024, 7, published, tzinfo=UTC),
            valid_until=datetime(2024, 8, 1, tzinfo=UTC),
            currency="USD",
            aud_per_unit=rate,
        )

    first, second = fx(2, "1.51", 5), fx(4, "1.52", 6)
    revision = record_marks(
        db,
        ledger.owner,
        db.execute("SELECT revision FROM owner").fetchone()[0],
        (first, second, fx(5, "8", 15)),
    )
    current = ledger.snapshot("2024-07-09T14:00:00Z")
    assert not current.valuation.reconciliation.verified_accounts
    assert not current.mandate.event_fx
    record_marks(db, ledger.owner, revision, (fx(2, "9", 3),))
    manifest = export_actuals(db, current, FY, ledger.path)
    assert "partial_year" in manifest.gaps
    rows = {e["kind"]: e for e in read(ledger.path)["events"]}
    for kind, aud, mark in (
        ("distribution", "15.10", first),
        ("drp", "-12.08", first),
        ("award", "30.40", second),
    ):
        item = rows[kind]
        assert item["gross_aud"] == aud and item["aud_reason"] is None
        assert item["reporting_fx"]["source_id"] == str(mark.id)
        assert "dated_fx_missing" not in item["flags"]
    assert rows["withdrawal"]["aud_reason"] == "dated_fx_missing"  # policy cap


@pytest.mark.parametrize("damage", ["duplicate", "residency", "activity"])
def test_offline_check_rejects_inconsistent_gaps(simple, damage):
    from desk.exchange import Actuals, Manifest, _check

    m = read(simple.path, "manifest.json")
    if damage == "duplicate":
        m["gaps"].append(m["gaps"][0])
    elif damage == "residency":
        m["gaps"].remove("residency_unknown")
    else:
        m["gaps"].append("no_fy_activity")
    with pytest.raises(ValueError):
        _check(
            Manifest.model_validate_json(canonical(m)),
            Actuals.model_validate_json(canonical(read(simple.path))),
        )


@pytest.mark.parametrize(
    "damage", ["buy", "sell", "withdrawal", "fee", "negative", "excess"]
)
def test_offline_check_rejects_balanced_invalid_movements(db, ledger, damage):
    from desk.exchange import Actuals, _check, _controls, export_actuals

    ledger.record(
        row("buy", "lot", "2024-07-03", "-30", "3", fee="0", price="10"),
        row("deposit", "cash", "2024-07-04", "10", instrument=None),
        row("dividend", "div", "2024-07-05", "10", withheld="2"),
    )
    m = export_actuals(db, ledger.snapshot(), FY, ledger.path)
    a = read(ledger.path)
    buy, cash, dividend = a["events"]
    if damage == "buy":
        buy.update(quantity="-3", gross="30", gross_aud="30")
        for leg, amount in zip(buy["legs"], ("-3", "3", "30", "-30"), strict=True):
            leg["delta"] = amount
    elif damage == "sell":
        buy["kind"] = "sell"
    elif damage in ("withdrawal", "fee"):
        cash["kind"] = damage
        if damage == "fee":
            cash["legs"][1]["compartment"] = "expense"
    else:
        withheld = -1 if damage == "negative" else 11
        dividend["withheld"] = str(withheld)
        dividend["legs"][2]["delta"] = str(-withheld)
        dividend["legs"][3]["delta"] = str(withheld)
    actuals = Actuals.model_validate_json(canonical(a))
    # Recompute controls so neither a stale aggregate nor a stale review page
    # can mask a verifier that accepts the invalid event itself.
    with pytest.raises(ValueError):
        _check(m, actuals.model_copy(update={"controls": _controls(actuals.events)}))
