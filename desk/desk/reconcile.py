"""Independent statement checks, not posting checksums.

Reserved reviewed control markers: reference='local_day_end' denotes the
exclusive next midnight in the statement zone; component='outstanding_undelivered'
denotes allocated awards net of lapses, withholding and actual deliveries.
"""

import json
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, localcontext
from functools import cache
from typing import Literal, Self
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from desk import evidence
from desk.awards import awards, tranche_states
from desk.db import DB, ID, Cut
from desk.imports import Basis, Movement
from desk.journal import Book, Commodity, Gap, replay
from desk.lots import inventory
from desk.scope import Text, next_revision, scope_at
from desk.transfers import match

Dimension = Literal["cash", "units", "award"]
State = Literal["verified", "incomplete", "unavailable"]
Reason = Literal[
    "difference",
    "bridge_missing",
    "missing_ledger",
    "missing_control",
    "cut_unknown",
    "cut_ambiguous",
    "basis_mismatch",
    "conflict",
    "independence_missing",
    "evidence_unavailable",
    "measure_unknown",
    "pending_unknown",
    "settled_unknown",
    "precision_mismatch",
    "settlement_unknown",
    "settlement_overdue",
    "transfer_unmatched",
]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class Resolution(_Record):
    owner_id: ID
    account_id: ID
    expected_revision: int = Field(ge=0)
    action: Literal["acknowledge", "exclude", "correct", "add_evidence"]
    reason: Text
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    control_id: ID | None = None
    evidence_id: ID | None = None
    # Explicit owner review of the cited stream over the entire interval.
    complete: bool = False

    @model_validator(mode="after")
    def interval(self) -> Self:
        start, end = self.starts_at.astimezone(UTC), self.ends_at.astimezone(UTC)
        if (
            start > end
            or (self.action == "correct" and start != end)
            or (self.action == "add_evidence" and start == end)
        ):
            raise ValueError("invalid affected interval")
        if self.complete != (self.action == "add_evidence"):
            raise ValueError("bridge requires explicit completeness review")
        cited = self.action in ("correct", "add_evidence")
        if cited != (self.control_id is not None) or cited != (
            self.evidence_id is not None
        ):
            raise ValueError("invalid citations")
        return self


class Decision(Resolution):
    revision: int
    id: ID


class _Key(_Record):
    dimension: Dimension
    commodity: Commodity
    tranche: str | None = None


class Check(_Key):
    account_id: ID
    basis: Basis
    control_id: ID | None = None
    statement_at: datetime | None = None
    statement_date: date | None = None
    zone: str | None = None
    coverage_id: ID | None = None
    expected: Decimal | None = None  # ledger at the statement cut, before rounding
    actual: Decimal | None = None
    delta: Decimal | None = None  # raw statement less ledger, even for rounded matches
    projected: Decimal | None = None  # same basis at T
    precision: int | None = None
    rounding: Literal["half_even", "half_up"] | None = None
    implied_zero: bool = False
    reason: Reason | None = None


class Status(_Record):
    account_id: ID
    as_of: datetime
    ownership: str
    quantity: State
    cash: State
    award: State
    availability: Literal["observed", "incomplete", "unavailable"]
    valuation: Literal["unavailable"] = "unavailable"
    history: State
    basis: State
    reasons: tuple[str, ...]
    journal_gaps: tuple[Gap, ...]
    quarantines: tuple[ID, ...]
    eligible: bool


class Reconciliation(_Record):
    cut: Cut
    checks: tuple[Check, ...]
    statuses: tuple[Status, ...]
    decisions: tuple[Decision, ...]
    verified_accounts: tuple[ID, ...]
    excluded: tuple[ID, ...]
    # No assertion of whole-account applicability or valuation at this stage.
    coverage: Literal["partial", "unavailable"]


_Statement = tuple[ID, Dimension, Basis, datetime | None]


class _Source(_Record):
    id: ID
    account_id: ID
    revision: int
    document_id: ID
    basis: Basis
    zone: str
    start: date
    end: date
    original_digest: str | None
    independent: bool
    digest: str
    status: str
    instrument_id: ID | None
    data: Movement | None

    @property
    def key(self) -> _Key:
        d = self.data.details
        return _Key(
            dimension=d.dimension,
            commodity=self.data.currency or self.instrument_id,
            tranche=d.tranche if d.dimension == "award" else None,
        )

    @property
    def statement(self) -> _Statement:
        return self.document_id, self.key.dimension, self.basis, self.instant

    @property
    def comparison_rule(self) -> tuple[str | None, int, bool]:
        d = self.data.details
        return d.rounding, d.precision, bool(d.cut)

    @property
    def instant(self) -> datetime | None:
        d = self.data.details
        if d.cut:
            return d.cut.astimezone(UTC)
        if d.reference != "local_day_end":
            return None
        local = datetime.combine(
            self.data.effective_date + timedelta(days=1), time.min, ZoneInfo(self.zone)
        )
        if local.utcoffset() != local.replace(fold=1).utcoffset():
            return None  # repeated or nonexistent midnight
        return local.astimezone(UTC)

    def problem(self) -> Reason | None:
        if not self.independent:
            return "independence_missing"
        d = self.data.details
        if (
            self.basis != d.basis
            or (d.dimension != "cash" and self.basis == "available")
            or (d.dimension == "award" and self.basis != "trade_date")
        ):
            return "basis_mismatch"
        if d.dimension == "award" and d.component != "outstanding_undelivered":
            return "measure_unknown"
        if not self.instant:
            return "cut_unknown"
        if d.cut:
            local = d.cut.astimezone(ZoneInfo(self.zone))
            day = self.data.effective_date
            if d.reference == "local_day_end" or not (
                local.date() == day
                or (
                    local.time() == time.min and local.date() == day + timedelta(days=1)
                )
            ):
                return "cut_ambiguous"
        return None


def _sources(db: DB, cut: Cut, evidence_rows: tuple[ID, ...] = ()) -> dict[ID, _Source]:
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT r.id,b.account_id,j.revision,b.id AS document_id,b.basis,b.zone,
                lower(b.period) AS start,upper(b.period) AS end,b.original_digest,b.digest,
                d.status,d.instrument_id,d.data
            FROM journal_batch j JOIN import_approval a ON a.id=j.batch_id
            JOIN row_decision d ON d.preview_id=a.preview_id
            JOIN source_row r ON r.id=d.row_id JOIN capture c ON c.id=r.capture_id
            JOIN document b ON b.id=c.document_id
            WHERE (b.account_id=ANY(%s) OR r.id=ANY(%s))
                AND j.revision<=%s AND d.status<>'header'
            ORDER BY j.revision,r.line,r.id
        """,
            (list(cut.scope), list(evidence_rows), cut.known_revision),
        )
        # T3 checks distinct original locators. A previously admitted ledger
        # CSV cannot become independent evidence by re-labelling it an original.
        records = rows.fetchall()
        canonical = {(r["account_id"], r["digest"]) for r in records}
        result = {}
        for row in records:
            data = row.pop("data")
            movement = Movement.model_validate_json(json.dumps(data)) if data else None
            original = row["original_digest"]
            independent = (
                original is not None and (row["account_id"], original) not in canonical
            )
            result[row["id"]] = _Source(data=movement, independent=independent, **row)
        return result


def _decisions(db: DB, cut: Cut) -> tuple[Decision, ...]:
    with db.cursor(row_factory=dict_row) as cursor:
        return tuple(
            Decision(**r)
            for r in cursor.execute(
                """
            SELECT *,revision-1 AS expected_revision FROM gap_resolution
            WHERE account_id=ANY(%s) AND revision<=%s ORDER BY revision
        """,
                (list(cut.scope), cut.known_revision),
            )
        )


def _retired_controls(decisions: tuple[Decision, ...]) -> set[ID]:
    return {r.control_id for r in decisions if r.action == "correct"}


def _active_sources(
    sources: dict[ID, _Source], decisions: tuple[Decision, ...], at: datetime
) -> tuple[dict[ID, list[_Source]], set[_Statement]]:
    # Scope dates and checks must see the same controls and quarantines.
    retired = _retired_controls(decisions)
    corrected = set()
    active = defaultdict(list)
    for source in sources.values():
        if source.id in retired:
            corrected.add(source.statement)
            continue
        if source.status == "control":
            instant = source.instant
            if instant and instant > at:
                continue
            if (
                not instant
                and source.data.effective_date
                > at.astimezone(ZoneInfo(source.zone)).date()
            ):
                continue
        elif (
            source.status == "quarantine"
            and source.start > at.astimezone(ZoneInfo(source.zone)).date()
        ):
            continue
        active[source.account_id].append(source)
    return active, corrected


def _verify(db: DB, source: _Source) -> None:
    evidence.verify(db, source.digest)
    if source.original_digest:
        evidence.verify(db, source.original_digest)


def _same_measurement(old: _Source, new: _Source) -> bool:
    if old.instant is not None:
        return old.instant == new.instant and bool(old.data.details.cut) == bool(
            new.data.details.cut
        )
    day = old.data.effective_date
    if new.data.effective_date != day or new.zone != old.zone:
        return False
    if old.data.details.reference != "local_day_end":
        return True
    # A repeated midnight needs an explicit offset, not just a same-day cut.
    local = new.instant.astimezone(ZoneInfo(old.zone))
    return local.date() == day + timedelta(days=1) and local.time() == time.min


def _validate_citations(db: DB, d: Resolution) -> None:
    cut = Cut(
        as_of=d.ends_at, known_revision=d.expected_revision, scope=(d.account_id,)
    )
    sources = _sources(db, cut)
    old, new = sources.get(d.control_id), sources.get(d.evidence_id)
    if (
        not old
        or old.status != "control"
        or not new
        or new.status not in ("candidate", "control")
    ):
        raise ValueError("posted control and evidence required")
    bases = {old.basis}
    if d.action == "correct":
        # Either the document or the row may have misstated the basis.
        bases.add(old.data.details.basis)
    if (
        not new.independent
        or new.original_digest == old.original_digest
        or new.basis not in bases
        or (old.instant is not None and old.instant != d.starts_at.astimezone(UTC))
    ):
        raise ValueError("independent same-basis evidence required")
    _verify(db, new)
    retired = _retired_controls(_decisions(db, cut))
    if old.id in retired or new.id in retired:
        raise ValueError("superseded control")
    if d.action == "correct":
        if (
            new.status != "control"
            or new.problem()
            or new.key != old.key
            or new.instant != d.starts_at.astimezone(UTC)
            or new.revision <= old.revision
            or not _same_measurement(old, new)
        ):
            raise ValueError("replacement must match the original measurement")
        return
    _verify(db, old)
    zone = ZoneInfo(new.zone)
    end = d.ends_at.astimezone(zone)
    if (
        old.problem()
        or old.basis == "available"
        or d.starts_at.astimezone(zone).date() < new.start
        or end.date() > new.end
        or (end.date() == new.end and end.time() != time.min)
    ):
        raise ValueError("incomplete statement interval")
    key = old.key
    if new.status != "candidate":
        raise ValueError("a balance is not intervening movement evidence")
    # The cited row must still be active, and must affect this stream in
    # the reviewed interval. A document date range alone proves nothing.
    events = replay(db, cut).events
    # A full local day covers date-only activity through its end, but not a
    # timed execution at the first instant of the following statement.
    if end.date() == new.end and any(e.instant == cut.as_of for e in events):
        raise ValueError("incomplete statement interval")
    event = next((e for e in events if e.logical_id == new.id), None)
    if not event or event.visible_at <= old.instant:
        raise ValueError("no active intervening movement")
    if key.dimension == "award":
        relevant = (
            new.data.kind == "award"
            and new.instrument_id == key.commodity
            and new.data.details.tranche == key.tranche
        )
    else:
        compartments = (
            ("units",) if key.dimension == "units" else ("settled", "unsettled")
        )
        relevant = any(
            p.commodity == key.commodity and p.compartment in compartments
            for p in event.postings
        )
    if not relevant:
        raise ValueError("unrelated evidence stream")


def resolve_gap(db: DB, decision: Resolution) -> int:
    d = Resolution.model_validate(decision)
    with next_revision(db, d.owner_id, d.expected_revision) as revision:
        if not db.execute(
            "SELECT 1 FROM account WHERE owner_id=%s AND id=%s",
            (d.owner_id, d.account_id),
        ).fetchone():
            raise ValueError("invalid resolution scope")
        if d.control_id:
            _validate_citations(db, d)
        db.execute(
            """INSERT INTO gap_resolution
            (owner_id,account_id,revision,action,reason,starts_at,ends_at,control_id,evidence_id,complete)
            VALUES (%(owner_id)s,%(account_id)s,%(revision)s,%(action)s,%(reason)s,
                    %(starts_at)s,%(ends_at)s,%(control_id)s,%(evidence_id)s,%(complete)s)""",
            d.model_dump() | {"revision": revision},
        )
        return revision


class _Balance(_Record):
    trade_date: Decimal | None
    settled: Decimal | None = None
    pending: Decimal | None = None
    has_pending: bool = False


def _balances(book: Book, account: ID) -> dict[_Key, _Balance]:
    events = [e for e in book.events if e.account_id == account]
    pending = [e for e in events if e.logical_id in book.pending]
    keys = {
        _Key(
            dimension="units" if p.compartment == "units" else "cash",
            commodity=p.commodity,
        )
        for e in events
        for p in e.postings
        if p.compartment in ("units", "settled", "unsettled")
    }
    result = {}
    for key in keys:
        c = key.commodity
        if key.dimension == "cash":
            settled = book.balance("settled", c, account)
            due = book.balance("unsettled", c, account)
            if settled is None and due is None:
                continue
            result[key] = _Balance(
                trade_date=None if settled is None else settled + (due or Decimal(0)),
                settled=settled,
                pending=due if due is not None else Decimal(0),
                has_pending=any(e.data.currency == c for e in pending),
            )
        else:
            units = book.balance("units", c, account)
            if units is None:
                continue
            fills = [e for e in pending if e.instrument_id == c]
            ambiguous = any(
                e.data.kind == "split"
                and e.instrument_id == c
                and e.visible_at >= f.earliest
                for f in fills
                for e in events
            )
            due = sum((f.data.quantity for f in fills), Decimal(0))
            result[key] = _Balance(
                trade_date=units,
                settled=None if ambiguous else units - due,
                pending=None if ambiguous else due,
                has_pending=bool(fills),
            )
    for state in awards(book):
        if state.account_id != account:
            continue
        key = _Key(
            dimension="award", commodity=state.instrument_id, tranche=state.tranche
        )
        amount = None
        if state.allocated is not None and key not in result:
            amount = state.allocated - state.lapsed - state.withheld - state.delivered
        result[key] = _Balance(trade_date=amount)
    return result


def _latest(sources: list[_Source], keys: set[_Key], corrected: set[_Statement]):
    # Exhaustiveness applies only to the same statement, dimension and basis.
    groups = defaultdict(list)
    for s in sources:
        groups[s.statement].append(s)
        keys.add(s.key)
    candidates = defaultdict(list)
    conflicting_coverage = set()
    for statement, rows in groups.items():
        document, dimension, basis, _ = statement
        undated = (document, dimension, basis, None)
        for row in rows:
            candidates[row.key, basis].append(row)
        coverage = {s.data.details.exhaustive for s in rows}
        if True in coverage and False in coverage:
            conflicting_coverage.update(s.id for s in rows)
        # An undated row could belong to any cut in this statement, even
        # after correction. Neither it nor an edited group proves omissions.
        if (
            coverage == {True}
            and statement not in corrected
            and undated not in corrected
            and undated not in groups
            and basis != "available"
            and len({(s.data.effective_date, s.comparison_rule) for s in rows}) == 1
            and not any(s.problem() for s in rows)
        ):
            for key in keys - {s.key for s in rows}:
                if key.dimension == dimension:
                    candidates[key, basis].append(rows[0])
    for (key, basis), rows in candidates.items():
        latest = max((s.instant for s in rows if s.instant), default=None)
        # A midnight cut can describe the preceding statement day. Do not
        # silently supersede an undated cut from that very same day.
        current = [s for s in rows if s.instant == latest]
        if latest:
            latest_days = defaultdict(lambda: date.min)
            for row in current:
                latest_days[row.zone] = max(
                    latest_days[row.zone], row.data.effective_date
                )
            current.extend(
                s
                for s in rows
                if not s.instant and s.data.effective_date >= latest_days[s.zone]
            )
        values = {(_observed(s, key), s.comparison_rule) for s in current}
        for s in current:
            yield key, basis, s, len(values) > 1 or s.id in conflicting_coverage


def _observed(s: _Source, key: _Key) -> Decimal:
    if s.key != key:
        return Decimal(0)
    return s.data.gross if key.dimension == "cash" else s.data.quantity


_BLOCKING = {
    "cut_ambiguous",
    "settlement_unknown",
    "settlement_overdue",
    "transfer_unmatched",
}


def _compare(
    key: _Key,
    source: _Source,
    conflict: bool,
    book: Book,
    earlier: Book,
    current: _Balance | None,
    bridge: Decision | None,
    unavailable: set[ID],
    originals: dict[ID, str | None],
) -> Check:
    d = source.data.details
    basis = source.basis
    account = source.account_id
    observed = _observed(source, key)
    why = source.problem()
    if source.id in unavailable:
        why = "evidence_unavailable"
    if not why and any(
        e.account_id == account
        and e.data.kind == f"opening_{key.dimension}"
        and (e.instrument_id or e.data.currency) == key.commodity
        and any(originals.get(row) == source.original_digest for row in e.evidence)
        for e in earlier.events
    ):
        why = "independence_missing"
    if not why and conflict:
        why = "conflict"
    if not why and source.instant != book.cut.as_of and not bridge:
        why = "bridge_missing"
    # T4 includes timed executions exactly at T. A local day-end never does.
    # Exclude them from the checkpoint and do not silently bridge that boundary.
    if not d.cut:
        midnight = {
            e.logical_id
            for e in earlier.events
            if e.account_id == account and e.instant == source.instant
        }
        if midnight:
            earlier = earlier.model_copy(
                update={
                    "events": tuple(
                        e for e in earlier.events if e.logical_id not in midnight
                    )
                }
            )
            if not bridge:
                why = why or "cut_ambiguous"
    expected = projected = delta = None
    if basis != "available":
        prior = _balances(earlier, account).get(key) if earlier is not book else current
        if source.instant and prior:
            expected = getattr(prior, basis)
        if current:
            projected = getattr(current, basis)
        if not prior or not current:
            why = why or "missing_ledger"
        elif expected is None or projected is None:
            why = (
                why
                or {
                    "award": "measure_unknown",
                    "cash": "settled_unknown",
                    "units": "pending_unknown",
                }[key.dimension]
            )
        if earlier is not book:
            for gap in earlier.gaps:
                if gap.account_id == account and gap.reason in _BLOCKING:
                    why = why or gap.reason
        if expected is not None:
            delta = observed - expected
            projected_for_comparison = expected
            if d.rounding:
                step = Decimal(1).scaleb(-d.precision)
                if observed.quantize(step) != observed:
                    why = why or "precision_mismatch"
                projected_for_comparison = expected.quantize(
                    step,
                    rounding=ROUND_HALF_UP
                    if d.rounding == "half_up"
                    else ROUND_HALF_EVEN,
                )
            if projected_for_comparison != observed:
                why = why or "difference"
    return Check(
        **key.model_dump(),
        account_id=account,
        basis=basis,
        control_id=source.id,
        statement_at=source.instant,
        statement_date=source.data.effective_date,
        zone=source.zone,
        coverage_id=bridge.id if bridge else None,
        expected=expected,
        actual=observed,
        delta=delta,
        projected=projected,
        precision=d.precision,
        rounding=d.rounding,
        implied_zero=source.key != key,
        reason=why,
    )


def _pending_zero_proven(checks: list[Check], at: datetime) -> bool:
    # A pending fill is not evidence of opening cash. Only an independent,
    # explicit zero together with a matched pending balance proves zero at T.
    settled = [c for c in checks if c.basis == "settled"]
    pending = [c for c in checks if c.basis == "pending"]
    return (
        bool(settled and pending)
        and all(c.statement_at == at and not c.implied_zero for c in settled + pending)
        and all(
            c.reason == "settled_unknown" and c.actual == 0 and not c.rounding
            for c in settled
        )
        and all(c.reason is None and c.delta == 0 for c in pending)
    )


def _checks(
    db: DB,
    book: Book,
    account: ID,
    sources: list[_Source],
    corrected: set[_Statement],
    decisions: tuple[Decision, ...],
    unavailable: set[ID],
    cash_covered: bool,
) -> list[Check]:
    at = book.cut.as_of
    controls = [s for s in sources if s.status == "control"]
    # Include voids and old-version corrections, which aren't visible in Book.
    last_change = db.execute(
        "SELECT coalesce(max(revision),0) FROM event WHERE account_id=%s AND revision<=%s",
        (account, book.cut.known_revision),
    ).fetchone()[0]
    independent = {s.id for s in sources if s.independent}
    bridges = {
        r.control_id: r
        for r in decisions
        if r.account_id == account
        and r.action == "add_evidence"
        and r.ends_at == at
        and r.revision > last_change
        and r.evidence_id not in unavailable
        and r.evidence_id in independent
    }
    balances = _balances(book, account)
    keys = set(balances)
    originals = {s.id: s.original_digest for s in sources}
    snapshots = {at: book}

    def compare(key: _Key, s: _Source, conflict: bool) -> Check:
        instant = s.instant or at
        if instant not in snapshots:
            snapshots[instant] = replay(
                db, book.cut.model_copy(update={"as_of": instant})
            )
        return _compare(
            key,
            s,
            conflict,
            book,
            snapshots[instant],
            balances.get(key),
            bridges.get(s.id) if key == s.key else None,
            unavailable,
            originals,
        )

    grouped = defaultdict(list)
    for key, _, s, conflict in _latest(controls, keys, corrected):
        grouped[key].append((s, conflict))
    checks = []
    for key in keys:
        rows = grouped[key]
        results = [compare(key, s, conflict) for s, conflict in rows]
        balance = balances.get(key)
        if (
            key.dimension == "cash"
            and balance
            and balance.has_pending
            and balance.settled is None
            and cash_covered
            and _pending_zero_proven(results, at)
        ):
            balances[key] = balance.model_copy(
                update={"settled": Decimal(0), "trade_date": balance.pending}
            )
            results = [compare(key, s, conflict) for s, conflict in rows]
        checks.extend(results)
        if not balance:
            continue
        bases = {c.basis for c in results}
        if "trade_date" in bases:
            continue
        if "settled" not in bases or (balance.has_pending and "pending" not in bases):
            missing = "pending" if "settled" in bases else "trade_date"
            checks.append(
                Check(
                    **key.model_dump(),
                    account_id=account,
                    basis=missing,
                    projected=getattr(balance, missing),
                    reason="missing_control",
                )
            )
    return sorted(
        checks,
        key=lambda c: (
            c.dimension,
            str(c.commodity),
            c.tranche or "",
            c.basis,
        ),
    )


def _state(checks: list[Check], dimension: Dimension, blocked: bool) -> State:
    relevant = [
        c for c in checks if c.dimension == dimension and c.basis != "available"
    ]
    if not relevant:
        return "unavailable"
    return "incomplete" if blocked or any(c.reason for c in relevant) else "verified"


def _coverage_days(book: Book, account: ID, rows: list[_Source]) -> set[date]:
    at = book.cut.as_of
    days = set()
    # Replay, not the documents corroborating it, determines event zones.
    # Date-only events straddling T still matter even though not yet booked.
    ambiguous = {
        g.logical_id
        for g in book.gaps
        if g.account_id == account and g.reason == "cut_ambiguous"
    }
    zones = {e.zone for e in book.events if e.account_id == account}
    zones.update(
        s.zone
        for s in rows
        if s.status in ("control", "quarantine") or s.id in ambiguous
    )
    for zone in zones:
        local = at.astimezone(ZoneInfo(zone))
        if local.time() != time.min:
            days.add(local.date())
            continue
        # Midnight can close yesterday's statement or measure today's opening.
        # A timed execution exactly at T also needs today's coverage.
        measured = {
            s.data.effective_date
            for s in rows
            if s.zone == zone
            and s.status == "control"
            and s.instant == at
            and s.problem() is None
        }
        if any(
            e.account_id == account and e.zone == zone and e.instant == at
            for e in book.events
        ):
            measured.add(local.date())
        days.update(
            measured
            or {(at - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date()}
        )
    return days or {at.date()}


def _event_evidence(db: DB, book: Book) -> dict[ID, set[ID]]:
    links = {e.logical_id: set(e.evidence) for e in book.events + book.origins}
    # A boundary flow or confirmed transit depends on the opposite leg even
    # when that leg is outside the report scope or not yet in the balances.
    legs = {i for t in book.transfer_links for i in (t.outgoing_id, t.incoming_id)}
    missing = legs - links.keys()
    if missing:
        links.update({i: {i} for i in missing})
        for event, row in db.execute(
            """SELECT logical_id,row_id FROM evidence_link
               WHERE logical_id=ANY(%s) AND revision<=%s""",
            (list(missing), book.cut.known_revision),
        ):
            links[event].add(row)
    return links


def _unavailable_rows(db: DB, sources: dict[ID, _Source]) -> set[ID]:
    unavailable = set()
    digest_ok: dict[str, bool] = {}
    for source in sources.values():
        for digest in (source.digest, source.original_digest):
            if not digest:
                continue
            if digest not in digest_ok:
                try:
                    evidence.verify(db, digest)
                    digest_ok[digest] = True
                except (ValueError, OSError):
                    digest_ok[digest] = False
            if not digest_ok[digest]:
                unavailable.add(source.id)
    return unavailable


def _unavailable_events(
    book: Book, links: dict[ID, set[ID]], unavailable: set[ID]
) -> set[ID]:
    affected = {i for i, rows in links.items() if unavailable.intersection(rows)}
    if not affected:
        return affected
    for transfer in book.transfer_links:
        pair = (transfer.outgoing_id, transfer.incoming_id)
        if affected.intersection(pair):
            affected.update(pair)
    # Parcel and sale lineage includes the delivery, not the tranche events
    # that establish its restrictions and clearance, even after a transfer.
    for state in tranche_states(book.events + book.origins):
        if any(e.logical_id in affected for e in state.events):
            affected.update(state.delivery_ids)
    return affected


def reconcile(db: DB, cut: Cut) -> Reconciliation:
    with localcontext(prec=80):
        return _reconcile(db, Cut.model_validate(cut))


def _reconcile(db: DB, cut: Cut) -> Reconciliation:
    owner = db.execute("SELECT id,revision FROM owner").fetchone()
    if len(set(cut.scope)) != len(cut.scope) or cut.known_revision > (
        owner[1] if owner else 0
    ):
        raise ValueError("invalid scope or knowledge revision")

    @cache
    def dispositions(day: date) -> dict[ID, str]:
        scope = scope_at(db, owner[0], day, cut.known_revision) if owner else None
        return {a.id: a.disposition(day) for a in scope.accounts} if scope else {}

    book = replay(db, cut)
    parcels = inventory(book)
    decisions = _decisions(db, cut)
    links = _event_evidence(db, book)
    required = {row for rows in links.values() for row in rows}
    sources = _sources(db, cut, tuple(required))
    unavailable = _unavailable_rows(db, sources) | (required - sources.keys())
    affected = _unavailable_events(book, links, unavailable)
    active, corrected = _active_sources(sources, decisions, cut.as_of)
    statuses = {}
    all_checks = []
    for account in sorted(cut.scope):
        rows = active[account]
        ownership = {
            dispositions(day).get(account, "missing_scope")
            for day in _coverage_days(book, account, rows)
        }
        disposition = ownership.pop() if len(ownership) == 1 else "missing_scope"
        journal_gaps = tuple(g for g in book.gaps if g.account_id == account)
        gaps = {g.reason for g in journal_gaps}
        quarantines = tuple(r.id for r in rows if r.status == "quarantine")
        if quarantines:
            gaps.add("quarantine")
        basis_items = [
            p
            for p in (*parcels.lots, *parcels.sales, *parcels.transit)
            if p.account_id == account
        ]
        if any(
            e.account_id == account and e.logical_id in affected for e in book.events
        ) or any(affected.intersection(p.lineage) for p in basis_items):
            gaps.add("evidence_unavailable")
        if any(
            r.account_id == account
            and r.action == "exclude"
            and r.starts_at <= cut.as_of <= r.ends_at
            for r in decisions
        ):
            gaps.add("owner_excluded")
        blocked = bool(gaps & (_BLOCKING | {"quarantine", "evidence_unavailable"}))
        checks = _checks(
            db,
            book,
            account,
            rows,
            corrected,
            decisions,
            unavailable,
            cash_covered=not blocked and disposition == "included",
        )
        all_checks.extend(checks)
        quantity = _state(checks, "units", blocked)
        cash = _state(checks, "cash", blocked)
        award = _state(checks, "award", blocked)
        available = [c for c in checks if c.basis == "available"]
        basis = "unavailable"
        if basis_items:
            basis = (
                "incomplete"
                if quantity != "verified"
                or any(p.basis_reason for p in basis_items)
                or "pending_adjustment" in gaps
                else "verified"
            )
        reasons = gaps | {c.reason for c in checks if c.reason}
        if disposition != "included":
            reasons.add(disposition)
        if "verified" not in (quantity, cash):
            reasons.add("no_verified_assets")
        statuses[account] = Status(
            account_id=account,
            as_of=cut.as_of,
            ownership=disposition,
            quantity=quantity,
            cash=cash,
            award=award,
            availability="unavailable"
            if not available
            else "incomplete"
            if any(c.reason for c in available)
            else "observed",
            history="incomplete"
            if gaps or any(c.reason for c in checks)
            else "unavailable",
            basis=basis,
            reasons=tuple(sorted(reasons)),
            journal_gaps=journal_gaps,
            quarantines=quarantines,
            eligible=disposition == "included"
            and "owner_excluded" not in gaps
            and "verified" in (quantity, cash)
            and "incomplete" not in (quantity, cash, award),
        )
    # A paired in-scope transfer depends on both endpoints. Do not certify
    # the other side (or transit) when one account is excluded.
    linked = [
        (t.source_id, t.target_id)
        for t in match(book)
        if t.source_id in statuses and t.target_id in statuses
    ]
    changed = True
    while changed:
        changed = False
        for left, right in linked:
            if statuses[left].eligible != statuses[right].eligible:
                key = left if statuses[left].eligible else right
                s = statuses[key]
                statuses[key] = s.model_copy(
                    update={
                        "eligible": False,
                        "reasons": tuple(sorted((*s.reasons, "transfer_dependency"))),
                    }
                )
                changed = True
    verified = tuple(i for i, s in statuses.items() if s.eligible)
    return Reconciliation(
        cut=cut,
        checks=tuple(all_checks),
        statuses=tuple(statuses.values()),
        decisions=decisions,
        verified_accounts=verified,
        excluded=tuple(i for i, s in statuses.items() if not s.eligible),
        coverage="partial" if verified else "unavailable",
    )
