"""Independent release controls, real durable imports and a second, pristine database."""

import csv
import json
import os
import signal
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from psycopg import sql

from desk import evidence, jobs
from desk.budget import Spend, record_spend
from desk.db import Cut
from desk.exchange import export_actuals, verify_bundle
from desk.imports import HEADER, ImportScope, approve, preview
from desk.journal import post, replay
from desk.lots import inventory
from desk.reports import report
from desk.review import review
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
from desk.valuation import FX, Price, record_marks

T = datetime(2024, 6, 20, 12, tzinfo=UTC)
PERIOD = Interval(start=date(2024, 6, 1), end=date(2024, 7, 1))
CONTROLS = json.loads((Path(__file__).parent / "fixtures/release.json").read_text())


@pytest.fixture
def recovery(connect_db, tmp_path, monkeypatch):
    name = "test_" + uuid4().hex
    ident = sql.Identifier(name)
    with connect_db("desk_test") as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        try:
            with connect_db(name) as empty:
                source = tmp_path / "source"
                destination = tmp_path / "restored"
                vault = tmp_path / "vault"
                vault.mkdir(mode=0o700)
                key = tmp_path / "keys" / "key"
                key.parent.mkdir(mode=0o700)
                key.touch(mode=0o600)
                key.write_bytes(os.urandom(32))
                monkeypatch.setenv("DESK_BACKUP_KEY_FILE", str(key))
                monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(source))
                monkeypatch.setenv("DESK_TEST_COMPOSE_TOOLS", "1")
                yield SimpleNamespace(
                    empty=empty,
                    source=source,
                    destination=destination,
                    key=key,
                    path=vault / "snapshot",
                )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(ident))


def row(
    ref,
    kind,
    day,
    gross=None,
    units=None,
    *,
    currency="AUD",
    fee=None,
    settlement=None,
    **details,
):
    security = units is not None or kind in (
        "split",
        "basis_adjustment",
        "distribution",
    )
    return {
        "external_id": ref,
        "kind": kind,
        "effective_date": f"2024-06-{day:02}",
        "gross": gross,
        "quantity": units,
        "instrument_ref": "XASX:SYN" if security else None,
        "currency": currency if gross is not None else None,
        "fee": fee,
        "settlement_date": settlement,
        "details_json": json.dumps(details),
    }


def control(amount, dimension="cash", currency="AUD", **details):
    cash = dimension == "cash"
    return row(
        dimension + currency,
        "control",
        20,
        amount if cash else None,
        None if cash else amount,
        currency=currency,
        basis="trade_date",
        precision=2,
        dimension=dimension,
        cut=T.isoformat(),
        **details,
    )


def setup(db, root, case):
    owner = uuid4()
    accounts = tuple(
        Account(
            id=uuid4(),
            provider="synthetic",
            entity="fixture",
            product="fixture",
            private_key=uuid4(),
            masked_label=label,
            mode="real",
            kind="native",
            coverage=PERIOD,
            exclusion_reason=None,
            ownership=Ownership(
                status="verified_sole", effective=PERIOD, evidence_id=uuid4(), share="1"
            ),
        )
        for label in (
            "AB" if case in ("partial_transfer", "restricted_transfer") else "A"
        )
    )
    ids = tuple(a.id for a in accounts)
    usd = case == "fx_settlement"
    instrument = Instrument(
        id=uuid4(),
        issuer_id=uuid4(),
        security_class="ordinary",
        kind="equity",
        quote_currency="USD" if usd else "AUD",
        quote_unit="share",
        multiplier="1",
    )
    onboard(
        db,
        MandateDraft(
            owner_id=owner,
            expected_revision=0,
            effective=PERIOD,
            accounts=accounts,
            restrictions=(),
            instruments=(instrument,),
            aliases=(
                AliasAssignment(
                    id=uuid4(),
                    namespace="ticker",
                    venue="XASX",
                    value="SYN",
                    instrument_id=instrument.id,
                    effective=PERIOD,
                ),
            ),
            mandate=Mandate(
                residency="unknown",
                income_definition="unknown",
                review_minutes=None,
                monthly_target_aud=None,
                monthly_ceiling_aud=None,
                source_validity_days=3,
            ),
        ),
    )
    files = []

    def admit(account, *rows, queue=False):
        ref = str(uuid4())
        original = root / (ref + ".txt")
        original.write_text(ref + json.dumps(rows))
        scope = ImportScope(
            owner_id=owner,
            account_id=ids[account],
            source_ref=ref,
            period=PERIOD,
            basis="trade_date",
            zone="UTC",
            issued=T.date(),
            observed=T,
            rights="synthetic",
            retain_until=None,
            parser_version="canonical/1",
            mapping_version="reviewed/1",
            original=original,
        )
        path = root / (ref + ".csv")
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, HEADER.split(","))
            writer.writeheader()
            for i, item in enumerate(rows, 1):
                writer.writerow(
                    {
                        "account_ref": ids[account],
                        "source_ref": ref,
                        "locator": f"page:1/item:{i}",
                        "group_ref": str(i),
                    }
                    | item
                )
        p = preview(db, path, scope)
        batch = approve(db, p.id, p.revision)
        assert not batch.quarantines
        files.append((path, scope, batch))
        if queue:
            db.execute(
                "INSERT INTO job(work_key) VALUES (%s)", ("import:" + str(batch.id),)
            )
            return batch
        return post(db, batch, batch.revision)

    return SimpleNamespace(
        owner=owner, ids=ids, instrument=instrument, files=files, admit=admit
    )


def populate(db, x, case):
    admit = x.admit
    if case == "duplicate_overlap":
        first = row("first", "deposit", 1, "100")
        admit(0, first)
        admit(0, first, row("second", "deposit", 2, "25"))
        admit(0, control("125"))
    elif case == "partial_transfer":
        admit(
            0,
            row("capital", "deposit", 1, "100"),
            row(
                "out",
                "transfer",
                4,
                "-40",
                reference="move",
                counterparty_ref=str(x.ids[1]),
            ),
        )
        admit(
            1,
            row(
                "in",
                "transfer",
                6,
                "40",
                reference="move",
                counterparty_ref=str(x.ids[0]),
            ),
        )
        admit(0, control("60"))
        admit(1, control("40"))
    elif case == "fx_settlement":
        admit(
            0,
            row("capital", "deposit", 1, "151"),
            row(
                "convert",
                "fx",
                2,
                "-151",
                fee="1",
                received_currency="USD",
                received="100",
                rate="1.50",
                fee_included=True,
            ),
            row(
                "fill",
                "buy",
                3,
                "-80",
                "2",
                currency="USD",
                fee="1",
                price="40",
                settlement="2024-06-05",
            ),
            row("settle", "settlement", 5, "-81", currency="USD", execution_ref="fill"),
        )
        admit(0, control("0"), control("19", currency="USD"), control("2", "units"))
    elif case == "distribution_drp":
        admit(
            0,
            row("payment", "distribution", 3, "10", withheld="2"),
            row(
                "drp",
                "drp",
                3,
                "-8",
                "0.5",
                fee="0",
                distribution_ref="payment",
                direct=False,
            ),
        )
        admit(0, control("0"), control("0.5", "units"))
    elif case == "split_amendment":
        admit(
            0,
            row("capital", "deposit", 1, "30"),
            row(
                "lot",
                "buy",
                2,
                "-30",
                "3",
                fee="0",
                price="10",
                settlement="2024-06-03",
            ),
            row("settle", "settlement", 3, "-30", execution_ref="lot"),
            row("split", "split", 4, numerator="2", denominator="1"),
        )
        adjustment = {
            "authority": "synthetic",
            "period": PERIOD.model_dump(mode="json"),
            "allocation_ref": "lot",
        }
        rev = admit(0, row("original", "basis_adjustment", 5, "1", **adjustment))
        x.old = Cut(as_of=T, known_revision=rev, scope=x.ids)
        report(db, x.old)
        admit(
            0,
            row(
                "amended",
                "basis_adjustment",
                5,
                "3",
                supersedes="original",
                **adjustment,
            ),
        )
        admit(0, control("0"), control("6", "units"))
    elif case == "restricted_transfer":
        award = {"plan": "p", "grant": "g", "tranche": "t", "restriction": "restricted"}
        admit(
            0,
            row("allocation", "award", 1, units="10", action="allocation", **award),
            row("delivery", "award", 3, "120", "10", action="delivery", **award),
            row(
                "out",
                "transfer",
                5,
                units="-4",
                reference="move",
                counterparty_ref=str(x.ids[1]),
                parcel_ref="delivery",
            ),
        )
        admit(
            1,
            row(
                "in",
                "transfer",
                8,
                units="4",
                reference="move",
                counterparty_ref=str(x.ids[0]),
            ),
        )
        admit(
            0,
            control("6", "units"),
            control("0", "award", component="outstanding_undelivered", tranche="t"),
        )
        admit(1, control("4", "units"))
    elif case == "missing_history":
        admit(
            0,
            row("seed", "opening_units", 1, units="2"),
            row("cash", "opening_cash", 1, "50"),
        )
        admit(0, control("45"), control("2", "units"))
    else:
        raise AssertionError(case)
    digest = evidence.store(db, b"synthetic marks", None)
    cite = {
        "digest": digest,
        "source": "synthetic",
        "licence": "synthetic",
        "locator": "line:1",
        "effective_at": T,
        "available_at": T,
        "valid_until": T + timedelta(days=1),
    }
    rev = db.execute("SELECT revision FROM owner").fetchone()[0]
    rev = record_marks(
        db,
        x.owner,
        rev,
        (
            Price(
                instrument_id=x.instrument.id,
                currency=x.instrument.quote_currency,
                price="40" if case == "fx_settlement" else "10",
                quote_unit="share",
                unadjusted=True,
                **cite,
            ),
            FX(currency="USD", aud_per_unit="1.5", **cite),
        ),
    )
    x.spend = Spend(
        obligation_id=uuid4(),
        charged_on=T.date(),
        category="service",
        provider="synthetic",
        status="bill",
        currency="AUD",
        amount="2",
        tax="0",
        price_version="1",
    )
    rev = record_spend(db, x.owner, rev, x.spend)
    x.cut = Cut(as_of=T, known_revision=rev, scope=x.ids)


def text(value):
    return None if value is None else format(value.normalize(), "f")


def observe(db, x, case, destination):
    r = report(db, x.cut)
    book = replay(db, x.cut)
    nav = r.valuation
    recon = nav.reconciliation
    lots = inventory(book).lots
    source = dict(
        db.execute("""SELECT r.id,d.data->>'external_id' FROM source_row r JOIN row_decision d ON d.row_id=r.id
        JOIN import_approval a ON d.preview_id=a.preview_id""")
    )
    totals = {
        "AUD": [text(book.balance("settled", "AUD", i)) for i in x.ids],
        "USD": [text(book.balance("settled", "USD", i)) for i in x.ids],
        "units": [text(book.balance("units", x.instrument.id, i)) for i in x.ids],
        "nav": text(nav.nav_aud),
        "coverage": recon.coverage,
        "excluded": [e.reason for e in nav.exclusions],
        "basis": [
            next(s.basis for s in recon.statuses if s.account_id == i) for i in x.ids
        ],
        "lots": sorted(
            [text(l.native_cost), text(l.basis_aud), l.basis_reason] for l in lots
        ),
        "links": {
            e.data.external_id: sorted(source[i] for i in e.evidence)
            for e in book.events
        },
    }
    assert totals == CONTROLS[case]
    if case == "missing_history":
        assert "history_unproven" in recon.statuses[0].reasons
        assert any(c.delta == -5 for c in recon.checks)
    if case == "restricted_transfer":
        assert len(nav.positions) == 2 and all(
            p.restriction == "restricted" and not p.clearance for p in nav.positions
        )
    if case == "split_amendment":
        assert inventory(replay(db, x.old)).lots[0].basis_aud == 31
    if case == "fx_settlement":
        before = replay(
            db,
            Cut(
                as_of=T.replace(day=4), known_revision=x.cut.known_revision, scope=x.ids
            ),
        )
        assert (
            before.balance("settled", "USD") == 100
            and before.balance("unsettled", "USD") == -81
        )
        assert book.balance("unsettled", "USD") == 0
    exported = export_actuals(db, r, "2023-24", destination)
    assert verify_bundle(destination, x.owner, "2023-24") == exported
    queue = review(db, r, T)
    assert queue.items and queue.budget.service.billed == 2
    return SimpleNamespace(
        digest=r.digest,
        totals=totals,
        statuses=recon.statuses,
        bundle=exported.content_id,
        events=set(db.execute("SELECT id FROM event")),
        alerts={a.key for a in queue.items},
        costs=set(db.execute("SELECT id FROM spend")),
    )


def retry_files(db, x):
    for path, scope, batch in x.files:
        p = preview(db, path, scope)
        approved = approve(db, p.id, p.revision)
        assert approved == batch
        post(db, approved, approved.revision)
    assert (
        record_spend(db, x.owner, x.cut.known_revision, x.spend) == x.cut.known_revision
    )


@pytest.fixture(params=CONTROLS)
def restore_replay_case(request, db, tmp_path, recovery, monkeypatch):
    from desk.backup import backup, restore_check

    case = request.param
    x = setup(db, tmp_path, case)
    populate(db, x, case)
    before = observe(db, x, case, tmp_path / "initial")
    for n in range(2):
        retry_files(db, x)
        assert observe(db, x, case, tmp_path / f"replay{n}") == before
    a = recovery
    manifest = backup(db, a.path)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(a.destination))
    corrupt = a.path.parent / "corrupt"
    corrupt.touch(mode=0o600)
    corrupt.write_bytes(a.path.read_bytes()[:-1] + bytes([a.path.read_bytes()[-1] ^ 1]))
    with pytest.raises(ValueError, match="authentication") as error:
        restore_check(corrupt, a.empty)
    result = restore_check(a.path, a.empty)
    assert result.manifest == manifest
    restored = observe(a.empty, x, case, tmp_path / "restored-report")
    retry_files(a.empty, x)
    assert observe(a.empty, x, case, tmp_path / "restored-replay") == restored == before
    return SimpleNamespace(
        before_digest=before.digest,
        restored_digest=restored.digest,
        before_totals=before.totals,
        restored_totals=restored.totals,
        new_events=len(restored.events - before.events),
        new_alerts=len(restored.alerts - before.alerts),
        new_costs=len(restored.costs - before.costs),
        corrupt_rejected=bool(error.value),
    )


def test_restore_replay(restore_replay_case):
    r = restore_replay_case
    assert r.before_digest == r.restored_digest and r.before_totals == r.restored_totals
    assert (
        r.new_events == 0
        and r.new_alerts == 0
        and r.new_costs == 0
        and r.corrupt_rejected
    )


def test_empty_only_and_wrong_key_schema_or_missing(db, recovery, monkeypatch):
    from desk.backup import backup, restore_check

    a = recovery
    digest = evidence.store(db, b"never in plaintext", None)
    backup(db, a.path)
    assert b"never in plaintext" not in a.path.read_bytes()
    with pytest.raises(FileExistsError):
        backup(db, a.path)
    with pytest.raises(ValueError):
        restore_check(a.path, db)
    with pytest.raises(ValueError):
        restore_check(a.path, a.empty)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(a.destination))
    with pytest.raises(FileNotFoundError):
        restore_check(a.path.parent / "missing", a.empty)
    key = a.key.read_bytes()
    a.key.write_bytes(os.urandom(32))
    with pytest.raises(ValueError, match="authentication"):
        restore_check(a.path, a.empty)
    a.key.write_bytes(key)
    a.empty.execute("CREATE TABLE unrelated(id int)")
    with pytest.raises(ValueError, match="empty"):
        restore_check(a.path, a.empty)
    assert not a.destination.exists() or not list(a.destination.iterdir())
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(a.source))
    (a.source / digest).unlink()
    with pytest.raises(ValueError):
        backup(db, a.path.parent / "lost")
    db.execute("UPDATE schema_migration SET checksum=repeat('0',64) WHERE version=1")
    with pytest.raises(ValueError, match="migration"):
        backup(db, a.path.parent / "invalid")


def test_backup_rejects_unmigrated_database(recovery):
    from desk.backup import backup

    with pytest.raises(ValueError, match="migration mismatch"):
        backup(recovery.empty, recovery.path)
    assert not recovery.path.exists()


def test_backup_failed_sync_leaves_no_archive_or_stage(db, recovery, monkeypatch):
    from desk.backup import backup

    def failed_sync(fd):
        raise OSError("archive sync failed")

    monkeypatch.setattr(os, "fsync", failed_sync)
    with pytest.raises(OSError, match="archive sync failed"):
        backup(db, recovery.path)
    assert not list(recovery.path.parent.iterdir())


def test_backup_publication_never_replaces_racing_file(db, recovery, monkeypatch):
    from desk.backup import backup

    sync = os.fsync

    def race(fd):
        sync(fd)
        with recovery.path.open("xb") as other:
            other.write(b"preserve")

    monkeypatch.setattr(os, "fsync", race)
    with pytest.raises(FileExistsError):
        backup(db, recovery.path)
    assert list(recovery.path.parent.iterdir()) == [recovery.path]
    assert recovery.path.read_bytes() == b"preserve"


def test_worker_posts_both_queued_approvals_once(db, recovery, tmp_path):
    x = setup(db, tmp_path, "duplicate_overlap")
    first = x.admit(0, row("a", "deposit", 1, "10"), queue=True)
    second = x.admit(0, row("b", "deposit", 2, "20"), queue=True)
    assert (first.revision, second.revision) == (2, 3)
    assert jobs.run_one(db, T)
    assert jobs.run_one(db, T)
    assert not jobs.run_one(db, T + jobs.LEASE)
    assert db.execute(
        "SELECT status,attempts FROM job WHERE work_key LIKE 'import:%'"
    ).fetchall() == [("succeeded", 1), ("succeeded", 1)]
    assert (
        db.execute("""SELECT b.revision,j.checkpoint FROM journal_batch b
        JOIN job j ON j.work_key='import:'||b.batch_id::text ORDER BY b.revision""").fetchall()
        == [(4, {"revision": 4}), (5, {"revision": 5})]
    )
    assert dict(
        db.execute("SELECT batch_id,count(*) FROM event GROUP BY batch_id")
    ) == {
        first.id: 1,
        second.id: 1,
    }


def test_worker_posts_buy_before_settlement_despite_reverse_job_ids(
    db, recovery, tmp_path
):
    x = setup(db, tmp_path, "split_amendment")
    buy = x.admit(
        0,
        row("capital", "deposit", 1, "30"),
        row("lot", "buy", 2, "-30", "3", fee="0", price="10", settlement="2024-06-03"),
        queue=True,
    )
    settlement = x.admit(
        0, row("settle", "settlement", 3, "-30", execution_ref="lot"), queue=True
    )
    for batch, job_id in ((buy, UUID(int=2)), (settlement, UUID(int=1))):
        db.execute(
            "UPDATE job SET id=%s WHERE work_key=%s", (job_id, f"import:{batch.id}")
        )

    assert jobs.run_one(db, T)
    assert jobs.run_one(db, T)
    assert db.execute(
        """SELECT j.work_key,j.status,j.attempts,j.last_error FROM job j
        JOIN journal_batch b ON j.work_key='import:'||b.batch_id::text
        ORDER BY b.revision"""
    ).fetchall() == [
        (f"import:{buy.id}", "succeeded", 1, None),
        (f"import:{settlement.id}", "succeeded", 1, None),
    ]


def worker_db_env(db):
    return {
        "DESK_DB_PORT": str(db.info.port),
        "DESK_DB_USER": db.info.user,
        "DESK_DB_NAME": db.info.dbname,
        "DESK_DB_PASSWORD": os.environ["DESK_TEST_PASSWORD"],
    }


def test_worker_cli_resumes_restored_queue(db, recovery, tmp_path, monkeypatch):
    from desk.backup import backup, restore_check

    x = setup(db, tmp_path, "duplicate_overlap")
    x.admit(0, row("queued", "deposit", 1, "10"), queue=True)
    x.admit(0, row("intervening", "deposit", 2, "20"))
    backup(db, recovery.path)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(recovery.destination))
    restored = recovery.empty
    assert restore_check(recovery.path, restored).acknowledged == 0
    query = "SELECT status,attempts FROM job WHERE work_key LIKE 'import:%'"
    assert restored.execute(query).fetchone() == ("queued", 0)
    env = worker_db_env(restored) | {"DESK_EVIDENCE_ROOT": str(recovery.destination)}
    with subprocess.Popen([sys.executable, "-m", "desk.worker"], env=env) as worker:
        try:
            deadline = monotonic() + 10
            while monotonic() < deadline and worker.poll() is None:
                status, attempts = restored.execute(query).fetchone()
                if attempts and status != "running":
                    break
                sleep(0.05)
            assert restored.execute(query).fetchone() == ("succeeded", 1)
            assert restored.execute("SELECT count(*) FROM event").fetchone() == (2,)
            worker.send_signal(signal.SIGINT)
            assert worker.wait(timeout=5) == 0
        finally:
            if worker.poll() is None:
                worker.kill()


def assert_worker_configuration_error(env):
    result = subprocess.run(
        [sys.executable, "-m", "desk.worker"],
        env=env,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 1 and not result.stdout
    assert (
        result.stderr.strip()
        == b"Worker stopped; check local configuration and database"
    )


def test_worker_cli_missing_configuration():
    assert_worker_configuration_error({})


@pytest.mark.parametrize("root", [None, str(Path(__file__).resolve().parent)])
def test_worker_cli_rejects_bad_evidence_root_before_claim(
    db, recovery, tmp_path, root
):
    x = setup(db, tmp_path, "duplicate_overlap")
    x.admit(0, row("queued", "deposit", 1, "10"), queue=True)
    env = worker_db_env(db)
    if root is not None:
        env["DESK_EVIDENCE_ROOT"] = root
    assert_worker_configuration_error(env)
    assert db.execute(
        "SELECT status,attempts,last_error FROM job WHERE work_key LIKE 'import:%'"
    ).fetchone() == ("queued", 0, None)


def test_crash_after_domain_commit_and_failed_import(
    db, connect_db, recovery, tmp_path, monkeypatch
):
    from desk.backup import backup, restore_check

    x = setup(db, tmp_path, "duplicate_overlap")
    batch = x.admit(0, row("capital", "deposit", 1, "100"), queue=True)

    def crash(*args):
        raise SystemExit

    with monkeypatch.context() as patch, connect_db() as worker:
        patch.setattr(jobs, "_finish", crash)
        with pytest.raises(SystemExit):
            jobs.run_one(worker, T)
    assert db.execute(
        "SELECT status,attempts,completed_at IS NOT NULL FROM job WHERE work_key LIKE 'import:%'"
    ).fetchone() == ("running", 1, True)
    assert db.execute("SELECT count(*) FROM event").fetchone() == (1,)
    backup(db, recovery.path)
    with connect_db() as restart:
        assert not jobs.run_one(restart, T + jobs.LEASE / 2)
        assert jobs.run_one(restart, T + jobs.LEASE)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(recovery.destination))
    assert restore_check(recovery.path, recovery.empty).acknowledged == 1
    for target in (db, recovery.empty):
        assert target.execute(
            "SELECT status,attempts FROM job WHERE work_key LIKE 'import:%'"
        ).fetchone() == ("succeeded", 1)
        assert target.execute("SELECT count(*) FROM event").fetchone() == (1,)
    target = recovery.empty
    target.execute("INSERT INTO job(work_key) VALUES (%s)", ("import:" + str(uuid4()),))
    with pytest.raises(ValueError, match="instant"):
        jobs.run_one(target, T.replace(tzinfo=None))
    for i in range(3):
        assert jobs.run_one(target, T + i * jobs.LEASE)
    assert not jobs.run_one(target, T + 3 * jobs.LEASE)
    assert target.execute(
        "SELECT attempts FROM job WHERE status='failed'"
    ).fetchone() == (3,)
    r = report(target, Cut(as_of=T, known_revision=batch.revision + 1, scope=x.ids))
    assert any(
        a.kind == "failed_import" for a in review(target, r, T + 3 * jobs.LEASE).items
    )


def test_restore_replays_only_destination_and_rejects_incompatible_schema(
    db, recovery, tmp_path, monkeypatch
):
    from desk import backup as recovery_tool

    x = setup(db, tmp_path, "duplicate_overlap")
    populate(db, x, "duplicate_overlap")
    before = report(db, x.cut)
    recovery_tool.backup(db, recovery.path)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(recovery.destination))
    with monkeypatch.context() as patch:
        patch.setattr(recovery_tool, "_migrations", lambda: ("incompatible",))
        with pytest.raises(ValueError, match="incompatible"):
            recovery_tool.restore_check(recovery.path, recovery.empty)
    assert recovery.empty.execute("SELECT to_regclass('public.owner')").fetchone() == (
        None,
    )
    for path, scope, _ in x.files:
        path.unlink()
        scope.original.unlink()
    result = recovery_tool.restore_check(recovery.path, recovery.empty)
    assert result.report_digests == (before.digest,)
    assert result.replayed == len(x.files) and result.unavailable == 0


def test_no_false_acknowledgement(db, recovery, monkeypatch):
    from desk.backup import backup, restore_check

    db.execute(
        """INSERT INTO job(work_key,status,attempts,lease_until,completed_at,checkpoint)
        VALUES (%s,'running',1,%s,%s,'{"revision":1}')""",
        (f"import:{uuid4()}", T + jobs.LEASE, T),
    )
    backup(db, recovery.path)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(recovery.destination))
    with pytest.raises(ValueError, match="proof"):
        restore_check(recovery.path, recovery.empty)
    with pytest.raises(ValueError, match="proof"):
        jobs.run_one(db, T + jobs.LEASE)
    assert db.execute("SELECT status FROM job").fetchone() == ("running",)


def test_backup_quiescence_and_native_version_guard(
    db, connect_db, recovery, monkeypatch
):
    from psycopg.errors import LockNotAvailable

    from desk import backup as recovery_tool

    with connect_db() as writer, writer.transaction():
        writer.execute("INSERT INTO job(work_key) VALUES('busy')")
        with pytest.raises(LockNotAvailable):
            recovery_tool.backup(db, recovery.path)
    assert not recovery.path.exists()
    monkeypatch.delenv("DESK_TEST_COMPOSE_TOOLS")

    def wrong_version(command, *, env, stderr):
        assert command == ["pg_dump", "--version"] and "PGPASSWORD" not in env
        return b"pg_dump (PostgreSQL) 14.2"

    monkeypatch.setattr(recovery_tool.subprocess, "check_output", wrong_version)
    with pytest.raises(ValueError, match="matching"):
        recovery_tool.backup(db, recovery.path)


def test_isolated_destination_and_tombstones(db, connect_db, recovery, monkeypatch):
    from desk.backup import backup, restore_check

    digest = evidence.store(db, b"tombstone", None)
    db.execute(
        "UPDATE blob SET retain_until=%s WHERE digest=%s", (date(2020, 1, 1), digest)
    )
    assert evidence.expire(db) == 1
    db.execute("INSERT INTO job(work_key) VALUES('pending')")
    backup(db, recovery.path)
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(recovery.destination))
    with (
        connect_db(recovery.empty.info.dbname),
        pytest.raises(ValueError, match="empty"),
    ):
        restore_check(recovery.path, recovery.empty)
    existing = recovery.destination / "existing"
    existing.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="empty"):
        restore_check(recovery.path, recovery.empty)
    assert existing.read_bytes() == b"preserve"
    existing.unlink()
    result = restore_check(recovery.path, recovery.empty)
    assert not result.manifest.blobs and not (recovery.destination / digest).exists()
    assert recovery.empty.execute("SELECT status,attempts FROM job").fetchone() == (
        "queued",
        0,
    )


def test_recovery_uses_utc_for_evidence_and_preserves_session_zone(
    db, recovery, tmp_path, monkeypatch
):
    from desk.backup import backup, restore_check

    x = setup(db, tmp_path, "duplicate_overlap")
    x.admit(0, row("capital", "deposit", 1, "100"), queue=True)
    for target in (db, recovery.empty):
        target.execute("SET TIME ZONE 'Pacific/Kiritimati'")
    verify = evidence.verify
    zones = []

    def checked(connection, digest):
        zones.append(connection.execute("SHOW TIME ZONE").fetchone()[0])
        verify(connection, digest)

    monkeypatch.setattr(evidence, "verify", checked)
    assert jobs.run_one(db, T)
    assert zones and set(zones) == {"UTC"}
    zones.clear()
    backup(db, recovery.path)
    assert zones and set(zones) == {"UTC"}
    zones.clear()
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(recovery.destination))
    assert restore_check(recovery.path, recovery.empty).replayed == 1
    assert zones and set(zones) == {"UTC"}
    for target in (db, recovery.empty):
        assert target.execute("SHOW TIME ZONE").fetchone() == ("Pacific/Kiritimati",)


@pytest.mark.parametrize(
    "parent,child",
    [
        ("key", "archive"),
        ("archive", "key"),
        ("key", "evidence"),
        ("evidence", "key"),
        ("archive", "evidence"),
        ("evidence", "archive"),
    ],
)
def test_backup_rejects_nested_directories(db, recovery, monkeypatch, parent, child):
    from desk.backup import backup

    dirs = {
        "key": recovery.key.parent,
        "archive": recovery.path.parent,
        "evidence": recovery.source,
    }
    recovery.source.mkdir(mode=0o700)
    dirs[child] = dirs[parent] / child
    dirs[child].mkdir(mode=0o700, parents=True)
    if child == "key":
        key = recovery.key.rename(dirs[child] / "key")
        monkeypatch.setenv("DESK_BACKUP_KEY_FILE", str(key))
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(dirs["evidence"]))
    target = dirs["archive"] / "snapshot"
    with pytest.raises(ValueError, match="separate"):
        backup(db, target)
    assert not target.exists()
