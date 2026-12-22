import csv
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg.errors import CheckViolation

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
def journal(db, tmp_path, monkeypatch):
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
        quote_currency="USD",
        quote_unit="share",
        multiplier="1",
    )
    draft = MandateDraft(
        owner_id=uuid4(),
        expected_revision=0,
        effective=period,
        accounts=(account,),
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
                        "currency": "USD",
                        "details_json": "{}",
                    }
                    | row
                )
        p = preview(db, path, scope)
        return approve(db, p.id, p.revision)

    def cut(revision, instant="2024-07-05T00:00:00Z"):
        return Cut(
            as_of=datetime.fromisoformat(instant),
            known_revision=revision,
            scope=(account.id,),
        )

    return SimpleNamespace(admit=admit, cut=cut, draft=draft, security=security.id)


DEPOSIT = {
    "kind": "deposit",
    "currency": "AUD",
    "gross": "151",
    "external_id": "capital",
}
FX = {
    "kind": "fx",
    "currency": "AUD",
    "gross": "-151",
    "fee": "1",
    "effective_date": "2024-06-21",
    "details_json": json.dumps(
        {
            "received_currency": "USD",
            "received": "100",
            "rate": "1.50",
            "fee_included": True,
        }
    ),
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
    "external_id": "S1",
    "effective_date": "2024-07-02",
    "gross": "-81",
    "details_json": '{"execution_ref":"F1"}',
}
OPEN = {
    "kind": "opening_units",
    "instrument_ref": "XNYS:SYN",
    "quantity": "2",
    "currency": "",
}
SELL = BUY | {"kind": "sell", "quantity": "-2", "gross": "80"}


@pytest.fixture
def fx_buy_case(db, journal):
    from desk.journal import post, replay

    batch = journal.admit(DEPOSIT, FX, SETTLE, BUY)
    assert not batch.quarantines
    revision = post(db, batch, batch.revision)
    before = replay(db, journal.cut(revision, "2024-07-01T04:00:00Z"))
    after = replay(db, journal.cut(revision))
    assert post(db, batch, batch.revision) == revision == 3
    assert replay(db, journal.cut(revision)).digest == after.digest
    assert db.execute("SELECT count(*) FROM event").fetchone() == (4,)
    assert db.execute(
        "SELECT work_key, status, checkpoint, completed_at IS NOT NULL FROM job"
    ).fetchone() == (f"journal:{batch.id}", "succeeded", {"revision": 3}, True)
    assert not after.gaps and after.available is None
    assert [e.data.kind for e in after.events] == ["deposit", "fx", "buy", "settlement"]
    assert after.events[1].data.details.rate.as_tuple().exponent == -2
    assert set(after.events[2].evidence) == {batch.groups[i].rows[0].id for i in (2, 3)}
    assert (
        str(after.balance("expense", "AUD"))
        == str(after.balance("expense", "USD"))
        == "1"
    )
    return SimpleNamespace(
        cash={c: str(after.balance("settled", c)) for c in ("AUD", "USD")},
        units=str(after.balance("units", journal.security)),
        pending_before=str(before.balance("unsettled", "USD")),
        pending_after=str(after.balance("unsettled", "USD")),
        imbalances=db.execute(
            "SELECT event_id, currency, instrument_id FROM posting GROUP BY 1,2,3 HAVING sum(delta) <> 0"
        ).fetchall(),
    )


def test_fx_buy(fx_buy_case):
    r = fx_buy_case
    assert r.cash == {"AUD": "0", "USD": "19"} and r.units == "2"
    assert r.pending_before == "-81" and r.pending_after == "0" and r.imbalances == []


def test_cut_uses_execution_instant_and_date_only_local_day_end(db, journal):
    from desk.journal import post, replay

    batch = journal.admit(BUY, SETTLE)
    rev = post(db, batch, batch.revision)
    assert not replay(db, journal.cut(rev, "2024-06-30T19:29:59Z")).events
    at = replay(db, journal.cut(rev, "2024-06-30T19:30:00Z"))
    assert str(at.balance("unsettled", "USD")) == "-81"
    assert at.balance("settled", "USD") is None
    partial = replay(db, journal.cut(rev, "2024-07-03T03:59:59Z"))
    assert [g.reason for g in partial.gaps] == ["cut_ambiguous"]
    assert str(partial.balance("unsettled", "USD")) == "-81"
    assert (
        str(
            replay(db, journal.cut(rev, "2024-07-03T04:00:00Z")).balance(
                "settled", "USD"
            )
        )
        == "-81"
    )
    assert not replay(db, Cut(as_of=at.cut.as_of, known_revision=rev, scope=())).events


def test_cash_and_sale_signs_and_fee_exclusive_fx(db, journal):
    from desk.journal import post, replay

    batch = journal.admit(
        OPEN,
        {"kind": "opening_cash", "gross": "10"},
        {"kind": "fee", "gross": "-2"},
        {"kind": "withdrawal", "gross": "-3"},
        SELL,
        SETTLE | {"gross": "79"},
        FX
        | {
            "gross": "-150",
            "details_json": FX["details_json"].replace("true", "false"),
        },
    )
    book = replay(db, journal.cut(post(db, batch, batch.revision)))
    assert str(book.balance("settled", "USD")) == "184"
    assert str(book.balance("settled", "AUD")) == "-151"
    assert str(book.balance("expense", "USD")) == "3"
    assert str(book.balance("external_capital", "USD")) == "3"
    assert str(book.balance("opening_equity", journal.security)) == "-2"
    assert str(book.balance("units", journal.security)) == "0"


def test_exact_large_gross_and_small_charge(db, journal):
    from desk.journal import post, replay

    batch = journal.admit(
        BUY
        | {
            "gross": "-99999999999999999999",
            "quantity": "1",
            "fee": "0.000000000000000001",
            "details_json": '{"price":"99999999999999999999"}',
            "settlement_date": "",
        }
    )
    book = replay(db, journal.cut(post(db, batch, batch.revision)))
    assert (
        format(book.balance("unsettled", "USD"), "f")
        == "-99999999999999999999.000000000000000001"
    )
    assert [gap.reason for gap in book.gaps] == ["settlement_unknown"]


def test_deferred_one_sided_group_aborts_whole_transaction(db, journal):
    from desk.journal import post

    batch = journal.admit(DEPOSIT, BUY)
    with pytest.raises(CheckViolation, match="balance"), db.transaction():
        post(db, batch, batch.revision)
        db.execute("""INSERT INTO posting (owner_id,event_id,account_id,line,compartment,currency,delta)
            SELECT owner_id,id,account_id,99,'settled','AUD',1 FROM event LIMIT 1""")
    assert_clean_rollback(db, batch)


def assert_clean_rollback(db, batch):
    assert db.execute("SELECT revision FROM owner").fetchone() == (batch.revision,)
    assert db.execute("SELECT max(revision) FROM revision").fetchone() == (
        batch.revision,
    )
    for table in ("job", "event", "posting", "journal_batch"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


@pytest.mark.parametrize(
    "rows",
    [
        [SETTLE | {"gross": "-80"}, BUY],
        [SETTLE | {"currency": "AUD"}, BUY],
        [SETTLE | {"effective_date": "2024-07-01"}, BUY],
        [SETTLE, BUY, SETTLE | {"external_id": "S2"}],
        [SETTLE, BUY, BUY | {"details_json": '{"price":"40","component":"B"}'}],
    ],
)
def test_invalid_settlement_rolls_back_all_groups(db, journal, rows):
    from desk.journal import SettlementError, post

    batch = journal.admit(DEPOSIT, *rows)
    assert not batch.quarantines
    with pytest.raises(SettlementError, match="line:"):
        post(db, batch, batch.revision)
    assert_clean_rollback(db, batch)


def test_unmatched_can_retry_only_after_revalidated_fence(db, journal):
    from desk.journal import SettlementError, post, replay

    unmatched = journal.admit(SETTLE)
    with pytest.raises(SettlementError, match="line:2"):
        post(db, unmatched, unmatched.revision)
    assert_clean_rollback(db, unmatched)
    fill = journal.admit(BUY)
    rev = post(db, fill, fill.revision)
    pending = replay(db, journal.cut(rev))
    assert [gap.reason for gap in pending.gaps] == ["settlement_overdue"]
    assert pending.balance("settled", "USD") is None
    with pytest.raises(ValueError, match="stale"):
        post(db, unmatched, unmatched.revision)
    new_rev = post(db, unmatched, rev)
    assert not replay(db, journal.cut(new_rev)).gaps
    assert replay(db, journal.cut(rev)).digest == pending.digest


@pytest.mark.parametrize(
    "rows",
    [
        [SELL],
        [SELL, OPEN | {"effective_date": "2024-07-01"}],
        [SELL, OPEN | {"effective_date": "2024-06-30"}],
        [BUY | {"gross": "-79"}],
        [FX | {"fee": "151"}],
        [{"kind": "interest", "gross": "10", "details_json": '{"withheld":"0"}'}],
    ],
)
def test_bad_or_unsupported_templates_do_not_promote(db, journal, rows):
    from desk.journal import post

    batch = journal.admit(DEPOSIT, *rows)
    assert not batch.quarantines
    with pytest.raises(ValueError):
        post(db, batch, batch.revision)
    assert_clean_rollback(db, batch)


def test_void_whole_group_and_later_settlement_preserves_prior_cut(db, journal):
    from desk.journal import post, replay, void

    first = journal.admit(
        DEPOSIT,
        BUY | {"group_ref": "linked"},
        {"group_ref": "linked", "kind": "fee", "gross": "-2"},
    )
    post(db, first, first.revision)
    second = journal.admit(SETTLE)
    rev = post(db, second, second.revision)
    before = replay(db, journal.cut(rev))
    event = next(e for e in before.events if e.data.kind == "buy")
    latest = void(db, event.id, "synthetic cancellation", rev)
    after = replay(db, journal.cut(latest))
    assert [e.data.kind for e in after.events] == ["deposit"]
    assert replay(db, journal.cut(rev)).digest == before.digest
    assert post(db, second, second.revision) == rev
    assert replay(db, journal.cut(latest)).digest == after.digest
    assert db.execute(
        "SELECT count(*) FROM event WHERE predecessor IS NOT NULL AND reason='synthetic cancellation'"
    ).fetchone() == (3,)
    with pytest.raises(ValueError):
        void(db, event.id, "again", latest)


def test_void_cannot_invalidate_downstream_sale(db, journal):
    from desk.journal import post, replay, void

    batch = journal.admit(OPEN, SELL)
    rev = post(db, batch, batch.revision)
    book = replay(db, journal.cut(rev))
    with pytest.raises(ValueError, match="negative"):
        void(db, book.events[0].id, "wrong opening", rev)
    assert db.execute("SELECT revision FROM owner").fetchone() == (rev,)
    assert replay(db, journal.cut(rev)).digest == book.digest


def test_competing_approval_and_post_are_serialized(db, connect_db, journal):
    from desk.journal import post

    a = journal.admit(DEPOSIT)
    b = journal.admit(BUY)
    ready = Barrier(2, timeout=5)

    def race(batch):
        with connect_db() as worker:
            ready.wait()
            try:
                return post(worker, batch, b.revision)
            except ValueError as exc:
                assert "stale" in str(exc)
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(race, (a, b))) == {None, 4}
    assert db.execute("SELECT count(*) FROM journal_batch").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM job").fetchone() == (1,)


def test_recheck_scope_and_stored_approval_and_never_overwrite_job(db, journal):
    from desk.journal import post

    batch = journal.admit(DEPOSIT)
    with pytest.raises(ValueError):
        post(db, batch.model_copy(update={"groups": ()}), batch.revision)
    with db.transaction(force_rollback=True):
        db.execute(
            "INSERT INTO job (work_key,status,lease_until) VALUES (%s,'running',now()+interval '1 minute')",
            (f"journal:{batch.id}",),
        )
        with pytest.raises(ValueError):
            post(db, batch, batch.revision)
        assert db.execute("SELECT status,checkpoint FROM job").fetchone() == (
            "running",
            None,
        )
    rev = onboard(
        db,
        journal.draft.model_copy(
            update={
                "expected_revision": batch.revision,
                "accounts": (),
                "instruments": (),
                "aliases": (),
            }
        ),
    )
    with pytest.raises(ValueError):
        post(db, batch, rev)
    assert db.execute("SELECT count(*) FROM event").fetchone() == (0,)


def test_overlap_links_corroborations_without_rebooking_or_controls_as_cash(
    db, journal
):
    from desk.journal import post, replay

    batch = journal.admit(DEPOSIT)
    rev = post(db, batch, batch.revision)
    overlap = journal.admit(
        DEPOSIT,
        {
            "kind": "control",
            "gross": "400",
            "details_json": '{"dimension":"cash","basis":"settled","precision":2}',
        },
        {"kind": "unknown"},
    )
    assert (
        len(overlap.controls)
        == len(overlap.quarantines)
        == len(overlap.corroborations)
        == 1
    )
    newest = post(db, overlap, overlap.revision)
    after = replay(db, journal.cut(newest))
    assert len(after.events) == 1
    assert len(after.events[0].evidence) == 2
    assert len(replay(db, journal.cut(rev)).events[0].evidence) == 1
    assert after.balance("settled", "AUD") == Decimal(151)
    assert after.balance("settled", "USD") is None


def test_fx_rate_must_explain_exact_source_principal(db, journal):
    from desk.journal import post

    batch = journal.admit(
        DEPOSIT,
        FX
        | {"details_json": FX["details_json"].replace("1.50", "1.500000000000000001")},
    )
    with pytest.raises(ValueError, match="rate"):
        post(db, batch, batch.revision)
    assert_clean_rollback(db, batch)


def test_pending_and_availability_are_not_free_cash(db, journal):
    from desk.journal import post, replay

    batch = journal.admit(BUY)
    rev = post(db, batch, batch.revision)
    pending = replay(db, journal.cut(rev, "2024-07-03T03:59:59Z"))
    assert not pending.gaps
    assert pending.pending == (pending.events[0].logical_id,)
    assert (
        pending.available is None
        and pending.availability_reason == "availability_unknown"
    )
    overdue = replay(db, journal.cut(rev, "2024-07-03T04:00:00Z"))
    assert [g.reason for g in overdue.gaps] == ["settlement_overdue"]


def test_separate_duplicate_settlement_and_late_ambiguity_are_rejected(db, journal):
    from desk.journal import SettlementError, post, replay

    first = journal.admit(BUY, SETTLE)
    rev = post(db, first, first.revision)
    for row in (
        SETTLE | {"external_id": "S2"},
        BUY | {"details_json": '{"price":"40","component":"B"}'},
    ):
        later = journal.admit(row)
        with pytest.raises(SettlementError) as exc:
            post(db, later, later.revision)
        assert exc.value.locator.startswith("line:")
        assert db.execute("SELECT revision FROM owner").fetchone() == (later.revision,)
        assert db.execute("SELECT count(*) FROM job").fetchone() == (1,)
    assert len(replay(db, journal.cut(rev)).events) == 2


def test_sequence_is_evidence_not_file_order(db, journal):
    from desk.journal import post, replay

    buy = BUY | {"details_json": '{"price":"40","sequence":1}'}
    sale = SELL | {"external_id": "F2", "details_json": '{"price":"40","sequence":2}'}
    batch = journal.admit(sale, buy)
    book = replay(db, journal.cut(post(db, batch, batch.revision)))
    assert [e.data.kind for e in book.events] == ["buy", "sell"]
    assert book.balance("units", journal.security) == 0


@pytest.mark.parametrize("sequence", [None, 1, 3])
def test_unproven_tied_or_negative_intraday_history(db, journal, sequence):
    from desk.journal import post

    buy = BUY | {"details_json": json.dumps({"price": "40", "sequence": sequence})}
    sale = SELL | {"external_id": "F2", "details_json": '{"price":"40","sequence":1}'}
    batch = journal.admit(buy, sale)
    with pytest.raises(ValueError, match="negative|ambiguous"):
        post(db, batch, batch.revision)
    assert_clean_rollback(db, batch)


def test_cash_seed_day_end_and_ambiguous_overlap(db, journal):
    from desk.journal import OpeningGap, post, replay

    batch = journal.admit(
        {"kind": "opening_cash", "gross": "10"}, {"kind": "fee", "gross": "-1"}
    )
    rev = post(db, batch, batch.revision)
    before = replay(db, journal.cut(rev, "2024-06-21T03:59:59Z"))
    assert before.balance("settled", "USD") is None
    assert {g.reason for g in before.gaps} == {"cut_ambiguous"}
    at = replay(db, journal.cut(rev, "2024-06-21T04:00:00Z"))
    assert at.balance("settled", "USD") == 9
    assert [g.reason for g in at.gaps] == ["history_unproven"]
    later = journal.admit({"kind": "withdrawal", "gross": "-1"})
    with pytest.raises(OpeningGap):
        post(db, later, later.revision)


def test_explicit_opening_bridge_with_sale_and_bound_retries(db, journal):
    from desk.journal import OpeningGap, post, replace_opening, replay, void

    first = journal.admit(OPEN, SELL)
    rev = post(db, first, first.revision)
    before = replay(db, journal.cut(rev))
    opening = before.events[0]
    backfill = journal.admit(
        BUY
        | {
            "external_id": "B1",
            "effective_date": "2024-06-10",
            "settlement_date": "",
            "details_json": '{"price":"40"}',
        }
    )
    with pytest.raises(OpeningGap):
        post(db, backfill, backfill.revision)
    assert db.execute("SELECT count(*) FROM job").fetchone() == (1,)
    reason = "reviewed complete unit bridge"
    latest = replace_opening(db, backfill, opening.id, reason, backfill.revision)
    after = replay(db, journal.cut(latest))
    assert [e.data.kind for e in after.events] == ["buy", "sell"]
    assert after.balance("units", journal.security) == 0
    assert "history_unproven" in {g.reason for g in after.gaps}
    assert after.events[0].evidence == (backfill.groups[0].rows[0].id,)
    assert replay(db, journal.cut(rev)).digest == before.digest
    assert db.execute(
        "SELECT replaced_opening_id,reason FROM journal_batch WHERE batch_id=%s",
        (backfill.id,),
    ).fetchone() == (opening.id, reason)
    assert (
        replace_opening(db, backfill, opening.id, reason, backfill.revision) == latest
    )
    with pytest.raises(ValueError):
        post(db, backfill, latest)
    with pytest.raises(ValueError):
        replace_opening(db, backfill, uuid4(), reason, latest)
    with pytest.raises(ValueError):
        replace_opening(db, backfill, opening.id, "different", latest)
    with pytest.raises(ValueError, match="negative"):
        void(db, after.events[0].id, "would invalidate sale", latest)
    assert replay(db, journal.cut(latest)).digest == after.digest


@pytest.mark.parametrize(
    "change",
    [
        {"gross": "150"},
        {"currency": "USD"},
        {"effective_date": "2024-06-22"},
        {"effective_date": "2024-06-21"},
    ],
)
def test_wrong_or_partial_cash_bridge_is_atomic(db, journal, change):
    from desk.journal import OpeningGap, post, replace_opening, replay

    first = journal.admit(
        {
            "kind": "opening_cash",
            "currency": "AUD",
            "gross": "151",
            "effective_date": "2024-06-21",
        }
    )
    rev = post(db, first, first.revision)
    (opening,) = replay(db, journal.cut(rev)).events
    backfill = journal.admit(DEPOSIT | change)
    with pytest.raises(OpeningGap):
        replace_opening(db, backfill, opening.id, "reviewed", backfill.revision)
    assert db.execute("SELECT revision FROM owner").fetchone() == (backfill.revision,)
    assert db.execute("SELECT count(*) FROM event").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM job").fetchone() == (1,)


def test_linked_opening_cannot_be_partially_replaced(db, journal):
    from desk.journal import OpeningGap, post, replace_opening, replay

    first = journal.admit(
        OPEN | {"group_ref": "seed"},
        {"kind": "opening_cash", "gross": "1", "group_ref": "seed"},
    )
    rev = post(db, first, first.revision)
    opening = next(
        e for e in replay(db, journal.cut(rev)).events if e.data.kind == "opening_units"
    )
    older = journal.admit(OPEN | {"effective_date": "2024-06-01"})
    with pytest.raises(OpeningGap):
        replace_opening(db, older, opening.id, "reviewed", older.revision)
    assert len(replay(db, journal.cut(older.revision)).events) == 2


@pytest.mark.parametrize("quarantine", [False, True])
def test_opening_replacement_needs_real_unquarantined_activity(db, journal, quarantine):
    from desk.journal import OpeningGap, post, replace_opening, replay

    first = journal.admit(
        {
            "kind": "opening_cash",
            "currency": "AUD",
            "gross": "151",
            "effective_date": "2024-06-21",
        }
    )
    rev = post(db, first, first.revision)
    (opening,) = replay(db, journal.cut(rev)).events
    if quarantine:
        backfill = journal.admit(DEPOSIT, {"kind": "unknown"})
        assert backfill.quarantines
    else:
        backfill = journal.admit(
            {"kind": "opening_cash", "currency": "AUD", "gross": "151"}
        )
    assert backfill.groups
    with pytest.raises(OpeningGap):
        replace_opening(db, backfill, opening.id, "reviewed", backfill.revision)
    assert db.execute("SELECT revision FROM owner").fetchone() == (backfill.revision,)
    assert replay(db, journal.cut(backfill.revision)).events == (opening,)
    assert db.execute("SELECT count(*) FROM job").fetchone() == (1,)


@pytest.mark.parametrize("split", [False, True])
def test_void_cannot_erase_or_partly_dismantle_a_reviewed_bridge(db, journal, split):
    from desk.journal import OpeningGap, post, replace_opening, replay, void

    first = journal.admit(
        {
            "kind": "opening_cash",
            "currency": "AUD",
            "gross": "151",
            "effective_date": "2024-06-21",
        }
    )
    rev = post(db, first, first.revision)
    (opening,) = replay(db, journal.cut(rev)).events
    if split:
        backfill = journal.admit(
            DEPOSIT | {"gross": "100"},
            DEPOSIT | {"gross": "51", "external_id": "other"},
        )
    else:
        backfill = journal.admit(DEPOSIT)
    latest = replace_opening(db, backfill, opening.id, "reviewed", backfill.revision)
    after = replay(db, journal.cut(latest))
    assert after.balance("settled", "AUD") == 151
    assert len(after.events) == len(backfill.groups) == (2 if split else 1)
    for event in after.events:
        with pytest.raises(OpeningGap):
            void(db, event.id, "would lose opening", latest)
        assert db.execute("SELECT revision FROM owner").fetchone() == (latest,)
        assert replay(db, journal.cut(latest)).digest == after.digest


def test_next_day_midnight_follows_date_only_units_without_uuid_tiebreak(db, journal):
    from desk.journal import post, replay

    buy = BUY | {
        "effective_date": "2024-06-29",
        "details_json": '{"price":"40","sequence":1}',
    }
    sale = SELL | {
        "external_id": "F2",
        "details_json": '{"price":"40","executed_at":"2024-06-30T00:00:00-04:00"}',
    }
    batch = journal.admit(sale, buy)
    rev = post(db, batch, batch.revision)
    after = replay(db, journal.cut(rev, "2024-06-30T04:00:00Z"))
    assert [event.data.kind for event in after.events] == ["buy", "sell"]
    assert after.balance("units", journal.security) == 0


def test_cannot_replace_a_seed_that_is_part_of_another_bridge(db, journal):
    from desk.journal import OpeningGap, post, replace_opening, replay

    seed = {
        "kind": "opening_cash",
        "currency": "AUD",
        "gross": "151",
        "effective_date": "2024-06-21",
    }
    first = journal.admit(seed)
    rev = post(db, first, first.revision)
    (opening,) = replay(db, journal.cut(rev)).events
    history = journal.admit(
        seed | {"gross": "100", "effective_date": "2024-06-15"},
        DEPOSIT | {"gross": "51"},
    )
    new = replace_opening(db, history, opening.id, "reviewed", history.revision)
    earlier = replay(db, journal.cut(new)).events[0]
    older = journal.admit(
        DEPOSIT
        | {"external_id": "other", "gross": "100", "effective_date": "2024-06-10"}
    )
    with pytest.raises(OpeningGap):
        replace_opening(db, older, earlier.id, "partial revision", older.revision)
    assert db.execute("SELECT revision FROM owner").fetchone() == (older.revision,)
    assert db.execute("SELECT count(*) FROM job").fetchone() == (2,)


def test_concurrent_retries_have_one_revision_and_immutable_checkpoint(
    db, connect_db, journal
):
    from desk.journal import post

    batch = journal.admit(DEPOSIT)
    ready = Barrier(2, timeout=5)

    def deliver():
        with connect_db() as worker:
            ready.wait()
            return post(worker, batch, batch.revision)

    with ThreadPoolExecutor(max_workers=2) as pool:
        workers = [pool.submit(deliver) for _ in range(2)]
        assert [worker.result() for worker in workers] == [3, 3]
    assert db.execute("SELECT revision FROM owner").fetchone() == (3,)
    assert db.execute("SELECT count(*) FROM event").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM job").fetchone() == (1,)
    for table in ("job", "posting", "event", "journal_batch"):
        with pytest.raises(CheckViolation, match="immutable"), db.transaction():
            db.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("case", ["queued", "expired"])
def test_worker_requires_exact_receipt_for_replaced_opening(db, journal, case):
    from desk import jobs
    from desk.journal import post, replace_opening, replay

    seed = journal.admit(
        {
            "kind": "opening_cash",
            "currency": "AUD",
            "gross": "151",
            "effective_date": "2024-06-21",
        }
    )
    first = post(db, seed, seed.revision)
    (opening,) = replay(db, journal.cut(first)).events
    batch = journal.admit(DEPOSIT)
    revision = replace_opening(db, batch, opening.id, "reviewed", batch.revision)
    before = replay(db, journal.cut(revision))
    now = datetime.now(UTC)
    key = f"import:{batch.id}"
    db.execute("INSERT INTO job(work_key) VALUES (%s)", (key,))
    if case == "expired":
        db.execute(
            """UPDATE job SET status='running',attempts=1,lease_until=%s,
        completed_at=%s,checkpoint=jsonb_build_object('revision',%s::int) WHERE work_key=%s""",
            (now, now - jobs.LEASE, revision, key),
        )
    assert jobs.run_one(db, now)
    assert db.execute(
        "SELECT status,checkpoint,completed_at IS NOT NULL FROM job WHERE work_key=%s",
        (key,),
    ).fetchone() == ("succeeded", {"revision": revision}, True)
    assert not jobs.run_one(db, now + jobs.LEASE)
    assert db.execute("SELECT revision FROM owner").fetchone() == (revision,)
    assert replay(db, journal.cut(revision)).digest == before.digest


@pytest.mark.parametrize("mismatched", [False, True])
def test_worker_cannot_ack_batch_without_matching_journal_receipt(
    db, journal, mismatched
):
    from desk import jobs
    from desk.scope import next_revision

    batch = journal.admit(DEPOSIT)
    # Simulate a damaged restore: batch marker but no matching durable receipt.
    with next_revision(db, batch.owner_id, batch.revision) as revision:
        db.execute(
            "INSERT INTO journal_batch(batch_id,owner_id,revision) VALUES (%s,%s,%s)",
            (batch.id, batch.owner_id, revision),
        )
        if mismatched:
            db.execute(
                """INSERT INTO job(work_key,status,checkpoint,completed_at)
            VALUES (%s,'succeeded','{"revision":0}',clock_timestamp())""",
                (f"journal:{batch.id}",),
            )
    key = f"import:{batch.id}"
    db.execute("INSERT INTO job(work_key) VALUES (%s)", (key,))
    now = datetime.now(UTC)
    for i in range(jobs.MAX_ATTEMPTS):
        assert jobs.run_one(db, now + i * jobs.LEASE)
    assert db.execute(
        "SELECT status,checkpoint,completed_at FROM job WHERE work_key=%s", (key,)
    ).fetchone() == ("failed", None, None)
    assert not db.execute("SELECT * FROM event").fetchall()
