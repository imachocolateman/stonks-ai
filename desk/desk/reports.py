"""Rebuildable, revision-pinned scorecard snapshots.

Owner intake: record_review explicitly confirms one complete account stream
(including quiet periods) from an admitted original. record_terms records the
cited pre-period election and the separate distribution schedule. pin_review
is the T11 explicit review action, never a side effect of reading a report.
All three return the new owner revision. Use report.cut for T10 replay.
"""

import json
from datetime import UTC, datetime, time
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from desk import evidence, reconcile
from desk.db import DB, ID, Cut
from desk.journal import Book, replay
from desk.performance import (
    BenchmarkRole,
    BenchmarkTerms,
    DistributionQuote,
    EventFX,
    IntervalReview,
    Scorecard,
    ScoreMandate,
    Stream,
    score,
)
from desk.scope import Instrument, next_revision, scope_at
from desk.valuation import Benchmark, Valuation, _Observations, _policies, value


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )


class PriorReview(_Record):
    digest: str
    as_of: datetime
    nav_delta: Decimal | None
    reason: str | None


class Report(_Record):
    owner_id: ID
    cut: Cut
    known_at: datetime
    policy_version: int | None
    calculation_version: Literal["score/1"] = "score/1"
    book_digest: str
    input_hashes: tuple[str, ...]
    mandate: ScoreMandate | None
    points: tuple[Valuation, ...]
    scorecard: Scorecard
    prior: PriorReview | None
    digest: str

    @property
    def valuation(self) -> Valuation:
        return self.points[-1]


def record_review(
    db: DB,
    owner_id: ID,
    expected_revision: int,
    *,
    account_id: ID,
    document_id: ID,
    locator: str,
    stream: Stream,
    starts_at: datetime,
    ends_at: datetime,
    complete: bool,
) -> int:
    with next_revision(db, owner_id, expected_revision) as revision:
        row = db.execute(
            """SELECT d.original_digest,d.zone,lower(d.period),upper(d.period),d.observed
            FROM document d JOIN capture c ON c.document_id=d.id
            JOIN source_row s ON s.capture_id=c.id JOIN journal_row j ON j.row_id=s.id
            WHERE d.owner_id=%s AND d.account_id=%s AND d.id=%s AND s.locator=%s
              AND j.status IN ('control','candidate','corroboration') AND j.revision<=%s
              AND NOT EXISTS (SELECT FROM document x WHERE x.owner_id=d.owner_id AND x.digest=d.original_digest)""",
            (owner_id, account_id, document_id, locator, expected_revision),
        ).fetchone()
        if not row or not row[0] or complete is not True:
            raise ValueError("independent reviewed original required")
        digest, zone, first, last, observed = row
        review = IntervalReview(
            account_id=account_id,
            document_id=document_id,
            locator=locator,
            stream=stream,
            starts_at=starts_at,
            ends_at=ends_at,
            complete=complete,
            digest=digest,
            revision=revision,
        )
        tz = ZoneInfo(zone)
        if (
            not datetime.combine(first, time.min, tz)
            <= starts_at
            < ends_at
            <= min(observed, datetime.combine(last, time.min, tz))
        ):
            raise ValueError("review outside statement interval")
        evidence.verify(db, digest)
        db.execute(
            """INSERT INTO interval_review (owner_id,revision,account_id,document_id,locator,stream,starts_at,ends_at,complete,digest)
            VALUES (%(owner_id)s,%(revision)s,%(account_id)s,%(document_id)s,%(locator)s,%(stream)s,%(starts_at)s,%(ends_at)s,%(complete)s,%(digest)s)""",
            review.model_dump() | {"owner_id": owner_id},
        )
        return revision


def record_terms(
    db: DB, owner_id: ID, expected_revision: int, terms: BenchmarkTerms
) -> int:
    t = BenchmarkTerms.model_validate(terms)
    with next_revision(db, owner_id, expected_revision) as revision:
        snapshot = scope_at(
            db, owner_id, t.starts_at.astimezone(UTC).date(), expected_revision
        )
        if (
            not snapshot
            or snapshot.revision != t.mandate_revision
            or t.elected_at.astimezone(UTC).date() not in snapshot.effective.dates()
            or t.recorded_revision is not None
            or t.elected_at >= t.starts_at
            or t.instrument_id
            not in (
                snapshot.mandate.portfolio_benchmark_id,
                snapshot.mandate.active_benchmark_id,
            )
            or not set(t.scope) <= {a.id for a in snapshot.accounts}
        ):
            raise ValueError("missing pre-period mandate election")
        # A later schedule may extend or correct distributions, not reprice
        # the elected alternative retrospectively for this starting cohort.
        for (payload,) in db.execute(
            """SELECT payload::text FROM benchmark_terms
            WHERE owner_id=%s AND mandate_revision=%s AND instrument_id=%s""",
            (owner_id, t.mandate_revision, t.instrument_id),
        ):
            old = BenchmarkTerms.model_validate_json(payload)
            if old.starts_at == t.starts_at and set(old.scope) == set(t.scope):
                schedule = {
                    "ends_at",
                    "distributions",
                    "distribution_digest",
                    "distribution_locator",
                    "recorded_revision",
                    "scope",
                }
                if old.model_dump(exclude=schedule) != t.model_dump(exclude=schedule):
                    raise ValueError("benchmark election is frozen")
        t = t.model_copy(update={"recorded_revision": revision})
        evidence.verify(db, t.election_digest)
        evidence.verify(db, t.distribution_digest)
        db.execute(
            """INSERT INTO benchmark_terms (owner_id,revision,mandate_revision,instrument_id,election_digest,distribution_digest,payload)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                owner_id,
                revision,
                t.mandate_revision,
                t.instrument_id,
                t.election_digest,
                t.distribution_digest,
                Jsonb(t.model_dump(mode="json")),
            ),
        )
        return revision


def pin_review(db: DB, owner_id: ID, expected_revision: int, digest: str) -> int:
    with next_revision(db, owner_id, expected_revision) as revision:
        if not db.execute(
            """INSERT INTO report_review(owner_id,revision,digest)
           SELECT owner_id,%s,digest FROM report_snapshot WHERE owner_id=%s AND digest=%s AND revision=%s""",
            (revision, owner_id, digest, expected_revision),
        ).rowcount:
            raise ValueError("unknown or stale report")
        return revision


def _prior(db: DB, owner: ID, valuation: Valuation) -> PriorReview | None:
    cut = valuation.cut
    row = db.execute(
        """SELECT s.digest,s.as_of,s.payload #>> '{points,-1,nav_aud}',s.payload #> '{points,-1,exclusions}'
        FROM report_review r JOIN report_snapshot s USING(owner_id,digest)
        WHERE r.owner_id=%s AND r.revision<=%s AND s.as_of<=%s AND s.scope=%s
        ORDER BY r.revision DESC LIMIT 1""",
        (owner, cut.known_revision, cut.as_of, list(cut.scope)),
    ).fetchone()
    if not row:
        return None
    digest, at, nav, excluded = row
    delta = None
    if (
        not excluded
        and not valuation.exclusions
        and nav is not None
        and valuation.nav_aud is not None
    ):
        with localcontext(prec=80):
            delta = valuation.nav_aud - Decimal(nav)
    return PriorReview(
        digest=digest,
        as_of=at.astimezone(UTC),
        nav_delta=delta,
        reason="scope_incomplete" if delta is None else None,
    )


def _available(db: DB, digest: str) -> bool:
    try:
        evidence.verify(db, digest)
        return True
    except (ValueError, OSError):
        return False


def _continuous(db: DB, owner: ID, cut: Cut, review: IntervalReview) -> bool:
    # Versions can begin and expire entirely between statement samples.
    # Admission is constant between changes to any of these intervals.
    days = {review.starts_at.date(), min(cut.as_of, review.ends_at).date()}
    dates = db.execute(
        """SELECT DISTINCT unnest(ARRAY[lower(m.effective),upper(m.effective),
          lower(o.effective),upper(o.effective),lower(o.coverage),upper(o.coverage)])
        FROM mandate_version m LEFT JOIN ownership_version o
          ON o.owner_id=m.owner_id AND o.revision=m.revision AND o.account_id=%s
        WHERE m.owner_id=%s AND m.revision<=%s""",
        (review.account_id, owner, cut.known_revision),
    )
    first, last = min(days), max(days)
    days.update(day for (day,) in dates if day and first < day < last)
    for day in sorted(days):
        state = scope_at(db, owner, day, cut.known_revision)
        if not state or not any(
            a.id == review.account_id and a.disposition(day) == "included"
            for a in state.accounts
        ):
            return False
    return True


def _reviews(db: DB, owner: ID, cut: Cut) -> tuple[IntervalReview, ...]:
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """SELECT account_id,document_id,locator,stream,starts_at,ends_at,complete,digest,revision
            FROM interval_review r WHERE owner_id=%s AND revision<=%s AND account_id=ANY(%s)
              AND starts_at<%s AND NOT EXISTS (
                SELECT FROM event e JOIN source_row s ON s.id=e.logical_id
                  JOIN capture c ON c.id=s.capture_id JOIN document d ON d.id=c.document_id
                WHERE e.owner_id=r.owner_id AND e.account_id=r.account_id
                  AND e.revision>r.revision AND e.revision<=%s
                  -- Corrections may change prior dates or linked allocations.
                  -- A new, strictly later movement leaves this interval intact.
                  AND (e.version>1 OR (e.movement #>> '{details,kind}') IN ('classification','basis_adjustment','drp')
                    OR CASE WHEN e.movement #>> '{details,executed_at}' IS NOT NULL
                       THEN (e.movement #>> '{details,executed_at}')::timestamptz <= r.ends_at
                       ELSE (e.movement->>'effective_date')::date::timestamp AT TIME ZONE d.zone < r.ends_at
                       END))
            ORDER BY revision""",
            (owner, cut.known_revision, list(cut.scope), cut.as_of, cut.known_revision),
        ).fetchall()
    reviews = (IntervalReview(**row) for row in rows if _available(db, row["digest"]))
    return tuple(r for r in reviews if _continuous(db, owner, cut, r))


def _benchmark_inputs(
    db: DB, owner: ID, cut: Cut, start: datetime
) -> tuple[tuple[BenchmarkTerms, ...], tuple[BenchmarkRole, ...]]:
    opening = scope_at(db, owner, start.date(), cut.known_revision)
    if not opening:
        return (), ("active", "portfolio")
    # A temporary or expiring mandate can change one role entirely between
    # samples. Resolve the winning version at every boundary, not just close.
    boundaries = db.execute(
        """SELECT DISTINCT unnest(ARRAY[lower(effective),upper(effective)])
        FROM mandate_version WHERE owner_id=%s AND revision<=%s""",
        (owner, cut.known_revision),
    )
    breaks: set[BenchmarkRole] = set()
    for (day,) in boundaries:
        if not day or not start.date() < day <= cut.as_of.date():
            continue
        state = scope_at(db, owner, day, cut.known_revision)
        if (
            not state
            or state.mandate.portfolio_benchmark_id
            != opening.mandate.portfolio_benchmark_id
        ):
            breaks.add("portfolio")
        if (
            not state
            or state.mandate.active_benchmark_id != opening.mandate.active_benchmark_id
        ):
            breaks.add("active")
    return _terms(db, owner, cut, start, opening.revision), tuple(sorted(breaks))


def _terms(
    db: DB, owner: ID, cut: Cut, start: datetime, revision: int
) -> tuple[BenchmarkTerms, ...]:
    result = {}
    for (payload,) in db.execute(
        """SELECT payload::text FROM benchmark_terms
        WHERE owner_id=%s AND revision<=%s AND mandate_revision=%s ORDER BY revision""",
        (owner, cut.known_revision, revision),
    ):
        t = BenchmarkTerms.model_validate_json(payload)
        if (
            set(t.scope) == set(cut.scope)
            and t.starts_at == start
            and t.ends_at == cut.as_of
        ):
            result[t.instrument_id] = t
    return tuple(
        t
        for t in result.values()
        if _available(db, t.election_digest) and _available(db, t.distribution_digest)
    )


def _payout_quotes(
    db: DB,
    owner: ID,
    marks: _Observations,
    policy: ScoreMandate,
    points: tuple[Valuation, ...],
) -> tuple[DistributionQuote, ...]:
    result = []
    sampled = {p.cut.as_of for p in points}
    for terms in policy.terms:
        with db.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute(
                """SELECT id,issuer_id,security_class,kind,quote_currency,quote_unit,multiplier
                FROM instrument WHERE id=%s AND owner_id=%s AND revision<=%s""",
                (terms.instrument_id, owner, marks.cut.known_revision),
            ).fetchone()
        security = Instrument(**row)
        for payment in terms.distributions:
            if payment.at in sampled:
                continue
            price, fx, reason = marks.quote(security, at=payment.at)
            if not reason:
                with localcontext(prec=80):
                    unit = (
                        price.price
                        * security.multiplier
                        * (fx.aud_per_unit if fx else Decimal(1))
                    )
                result.append(
                    DistributionQuote(
                        at=payment.at,
                        benchmark=Benchmark(
                            instrument_id=security.id, unit_aud=unit, reason=None
                        ),
                        observations=tuple(marks.used[m.id] for m in (price, fx) if m),
                    )
                )
    return tuple(result)


def _rates(marks: _Observations, book: Book) -> tuple[EventFX, ...]:
    result = []
    for e in book.events:
        if e.data.currency == "USD" and e.data.kind in (
            "fee",
            "fx",
            "buy",
            "sell",
            "dividend",
            "distribution",
            "interest",
        ):
            if e.account_id not in marks.caps:
                continue
            fx, _ = marks.fx("USD", e.account_id, e.visible_at)
            if fx:
                result.append(
                    EventFX(event_id=e.logical_id, observation=marks.used[fx.id])
                )
    return tuple(result)


def _boundary_instruments(
    db: DB, owner: ID, points: tuple[Valuation, ...]
) -> tuple[Instrument, ...]:
    # A purchase and full in-kind exit between statements can leave no
    # sampled position carrying the immutable quote unit and multiplier.
    needed = {
        f.commodity
        for p in points[1:]
        for f in p.flows
        if isinstance(f.commodity, ID)
        and f.visible_at == p.cut.as_of
        and f.aud is not None
    }
    needed.difference_update(pos.instrument.id for p in points for pos in p.positions)
    if not needed:
        return ()
    with db.cursor(row_factory=dict_row) as cursor:
        return tuple(
            Instrument(**row)
            for row in cursor.execute(
                """SELECT id,issuer_id,security_class,kind,quote_currency,quote_unit,multiplier
                FROM instrument WHERE owner_id=%s AND revision<=%s AND id=ANY(%s) ORDER BY id""",
                (owner, points[-1].cut.known_revision, list(needed)),
            )
        )


def _staggered(result: reconcile.Reconciliation) -> bool:
    # History and basis gaps are assessed separately by score. A wholly
    # unbridged account can also lack controls for newly opened commodities.
    absent = set()
    for status in result.statuses:
        reasons = set(status.reasons) - {
            "history_unproven",
            "no_verified_assets",
            "selection_missing",
            "pending_adjustment",
        }
        if status.eligible and not reasons:
            continue
        # Only a journal day straddling *another* account's statement can
        # be skipped. Never resolve the event time or waive an ambiguous control.
        if "bridge_missing" in reasons and any(
            g.reason == "cut_ambiguous" for g in status.journal_gaps
        ):
            if any(
                c.account_id == status.account_id
                and (c.reason == "cut_ambiguous" or c.statement_at == result.cut.as_of)
                for c in result.checks
            ):
                return False
            reasons.discard("cut_ambiguous")
        if "bridge_missing" in reasons and reasons <= {
            "bridge_missing",
            "missing_control",
        }:
            absent.add(status.account_id)
        elif reasons != {"transfer_dependency"}:
            return False
    return bool(absent) and not any(
        c.account_id in absent
        and c.statement_at == result.cut.as_of
        and c.basis != "available"
        for c in result.checks
    )


def _points(
    db: DB, book: Book, sources: dict, closing: Valuation
) -> tuple[Valuation, ...]:
    # Start at the first independently reconciled common statement sample.
    # Keep later discrepancies, but a statement for only part of the scope
    # does not supply a consolidated sample or establish a flow boundary.
    cut = book.cut
    active, _ = reconcile._active_sources(
        sources, closing.reconciliation.decisions, cut.as_of
    )
    instants = {
        s.instant
        for rows in active.values()
        for s in rows
        if s.status == "control" and s.instant and s.basis != "available"
    }
    points = []
    for at in sorted(instants - {cut.as_of}):
        if at >= cut.as_of:
            continue
        result = reconcile.reconcile(db, cut.model_copy(update={"as_of": at}))
        if not points and (result.excluded or not result.verified_accounts):
            continue
        if result.excluded and _staggered(result):
            continue
        points.append(value(db, result))
    return (*points, closing)


def report(db: DB, cut: Cut) -> Report:
    cut = Cut.model_validate(cut).model_copy(update={"scope": tuple(sorted(cut.scope))})
    with db.transaction():
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        row = db.execute(
            """SELECT o.id,r.recorded_at FROM owner o JOIN revision r ON o.id=r.owner_id
            WHERE r.revision=%s FOR SHARE OF o""",
            (cut.known_revision,),
        ).fetchone()
        if not row:
            raise ValueError("unknown report revision")
        owner, known_at = row
        book = replay(db, cut)
        closing = value(db, reconcile.reconcile(db, cut))
        links = reconcile._event_evidence(db, book)
        sources = reconcile._sources(
            db, cut, tuple(i for rows in links.values() for i in rows)
        )
        points = _points(db, book, sources, closing)
        snapshot = scope_at(db, owner, cut.as_of.date(), cut.known_revision)
        if snapshot:
            terms, breaks = _benchmark_inputs(db, owner, cut, points[0].cut.as_of)
            policy = ScoreMandate(
                **snapshot.mandate.model_dump(),
                reviews=_reviews(db, owner, cut),
                terms=terms,
                benchmark_breaks=breaks,
                boundary_instruments=_boundary_instruments(db, owner, points),
            )
            _, caps, _ = _policies(db, owner, book, closing.reconciliation)
            marks = _Observations(db, owner, cut, caps)
            policy = policy.model_copy(
                update={
                    "event_fx": _rates(marks, book),
                    "payout_quotes": _payout_quotes(db, owner, marks, policy, points),
                }
            )
        else:
            policy = ScoreMandate(
                residency="unknown",
                income_definition="unknown",
                review_minutes=None,
                monthly_target_aud=None,
                monthly_ceiling_aud=None,
                source_validity_days=None,
            )
        hashes = {
            d for s in sources.values() for d in (s.digest, s.original_digest) if d
        }
        hashes.update(o.mark.digest for p in points for o in p.observations)
        hashes.update(item.observation.mark.digest for item in policy.event_fx)
        hashes.update(
            o.mark.digest for q in policy.payout_quotes for o in q.observations
        )
        hashes.update(r.digest for r in policy.reviews)
        hashes.update(
            d for t in policy.terms for d in (t.election_digest, t.distribution_digest)
        )
        current = Report(
            owner_id=owner,
            cut=cut,
            known_at=known_at.astimezone(UTC),
            policy_version=snapshot.revision if snapshot else None,
            book_digest=book.digest,
            input_hashes=tuple(sorted(hashes)),
            mandate=policy if snapshot else None,
            points=points,
            scorecard=score(points, book, policy),
            prior=_prior(db, owner, closing),
            digest="",
        )
        payload = current.model_dump(mode="json", exclude={"digest"})
        digest = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        db.execute(
            """INSERT INTO report_snapshot(owner_id,revision,as_of,scope,digest,payload)
             VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (owner_id,digest) DO NOTHING""",
            (
                owner,
                cut.known_revision,
                cut.as_of,
                list(cut.scope),
                digest,
                Jsonb(payload),
            ),
        )
        return current.model_copy(update={"digest": digest})
