"""Live owner queue over a pinned report. Acknowledgements never resolve facts."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal, Self
from uuid import uuid5
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from desk import evidence
from desk.budget import Budget, budget
from desk.db import DB, ID
from desk.imports import Currency
from desk.reports import Report, pin_review
from desk.scope import scope_at
from desk.valuation import Mark, Valuation


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class Statement(_Record):
    account_id: ID
    due_on: date


class Action(_Record):
    key: ID
    action: Literal["dismiss", "defer"]
    until: AwareDatetime | None = None


class ReviewDetails(_Record):
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    minutes: int = Field(ge=0, le=1440)
    statements: tuple[Statement, ...] = ()
    actions: tuple[Action, ...] = ()


class ReviewEntry(ReviewDetails):
    reviewed_at: AwareDatetime

    @model_validator(mode="after")
    def valid(self) -> Self:
        if len({s.account_id for s in self.statements}) != len(self.statements) or len(
            {a.key for a in self.actions}
        ) != len(self.actions):
            raise ValueError("duplicate review item")
        for a in self.actions:
            if (a.action == "defer") != (a.until is not None) or (
                a.until and a.until.astimezone(UTC) <= self.reviewed_at.astimezone(UTC)
            ):
                raise ValueError("invalid deferral")
        return self


class Alert(_Record):
    key: ID
    kind: str
    reason: str
    account_id: ID | None
    evidence_ids: tuple[ID, ...]
    currency: Currency | None
    native_amount: Decimal | None
    amount_aud: Decimal | None
    material: bool | None
    action: Literal["dismiss", "defer"] | None = None
    until: datetime | None = None


class Review(_Record):
    digest: str
    as_of: datetime
    now: datetime
    budget: Budget
    statements: tuple[Statement, ...]
    fy_end: date
    last_review: ReviewEntry | None
    items: tuple[Alert, ...]
    all_clear: bool  # No pending review items, not a liquidity assertion.


class StaleReview(ValueError):
    """A submitted decision no longer describes the live queue item."""


def save_review(
    db: DB,
    owner_id: ID,
    expected_revision: int,
    entry: ReviewEntry,
    *,
    now: datetime | None = None,
    observed_at: datetime | None = None,
) -> int:
    """Pin the reviewed evidence and record elapsed minutes, actions and dates atomically."""
    entry = ReviewEntry.model_validate(entry)
    with db.transaction():
        row = db.execute(
            """SELECT (payload || jsonb_build_object('digest',digest))::text
            FROM report_snapshot s JOIN owner o ON o.id=s.owner_id AND o.revision=s.revision
            WHERE s.owner_id=%s AND s.revision=%s AND s.digest=%s FOR UPDATE OF o""",
            (owner_id, expected_revision, entry.digest),
        ).fetchone()
        if not row:
            raise ValueError("unknown or stale report")
        snapshot = Report.model_validate_json(row[0])
        if entry.reviewed_at < snapshot.cut.as_of or any(
            s.account_id not in snapshot.cut.scope for s in entry.statements
        ):
            raise ValueError("invalid review scope or instant")
        alerts = {}
        if entry.actions:
            # Compare only submitted targets: unrelated items remain open.
            live = now or entry.reviewed_at
            alerts = {a.key: a for a in review(db, snapshot, live).items}
            targets = {a.key for a in entry.actions}
            if not targets <= alerts.keys():
                raise StaleReview("unknown review exception")
            for at in {entry.reviewed_at, observed_at} - {None, live}:
                earlier = {a.key: a for a in review(db, snapshot, at).items}
                if any(earlier.get(key) != alerts[key] for key in targets):
                    raise StaleReview("review exception changed")
        revision = pin_review(db, owner_id, expected_revision, entry.digest)
        db.execute(
            "INSERT INTO review_session(owner_id,revision,reviewed_at,minutes) VALUES (%s,%s,%s,%s)",
            (owner_id, revision, entry.reviewed_at, entry.minutes),
        )
        for action in entry.actions:
            db.execute(
                """INSERT INTO review_action(owner_id,revision,alert_key,action,deferred_until,alert)
                 VALUES (%s,%s,%s,%s,%s,%s)""",
                (
                    owner_id,
                    revision,
                    action.key,
                    action.action,
                    action.until,
                    Jsonb(alerts[action.key].model_dump(mode="json")),
                ),
            )
        for statement in entry.statements:
            db.execute(
                "INSERT INTO statement_schedule(owner_id,revision,account_id,due_on) VALUES (%s,%s,%s,%s)",
                (owner_id, revision, statement.account_id, statement.due_on),
            )
        return revision


def _history(db: DB, owner: ID, scope: tuple[ID, ...], now: datetime):
    last = db.execute(
        """SELECT revision,digest,reviewed_at,minutes FROM review_session JOIN report_review USING(owner_id,revision)
        WHERE owner_id=%s ORDER BY revision DESC LIMIT 1""",
        (owner,),
    ).fetchone()
    if not last:
        return None, {}, {}
    revision, digest, at, minutes = last
    actions = {}
    recent_actions = []
    for rev, key, decision, until in db.execute(
        """SELECT DISTINCT ON (alert_key) revision,alert_key,action,deferred_until
        FROM review_action WHERE owner_id=%s ORDER BY alert_key,revision DESC""",
        (owner,),
    ):
        action = Action(key=key, action=decision, until=until)
        if rev == revision:
            recent_actions.append(action)
        if until is None or until > now:
            actions[key] = action
    statements = {}
    recent_dates = []
    for rev, account, due in db.execute(
        """SELECT DISTINCT ON (account_id) revision,account_id,due_on
        FROM statement_schedule WHERE owner_id=%s ORDER BY account_id,revision DESC""",
        (owner,),
    ):
        statement = Statement(account_id=account, due_on=due)
        if rev == revision:
            recent_dates.append(statement)
        if account in scope:
            statements[account] = statement
    return (
        ReviewEntry(
            digest=digest,
            reviewed_at=at,
            minutes=minutes,
            actions=tuple(recent_actions),
            statements=tuple(recent_dates),
        ),
        actions,
        statements,
    )


def _priority(item: Alert):
    urgency = {
        "failed_import": 0,
        "failed_job": 1,
        "stale_source": 2,
        "pending_job": 2,
        "validity_unknown": 2,
        "drawdown": 3,
        "cash_shortfall": 3,
        "reconciliation": 3,
        "valuation": 3,
        "budget_exhausted": 3,
        "statement_due": 3,
        "renewal_due": 3,
    }
    return (
        urgency.get(item.kind, 4),
        item.material is False,
        (item.amount_aud or Decimal(0)).copy_negate(),
        item.action is not None,
        item.kind,
        item.key,
    )


def review(db: DB, report: Report, now: datetime) -> Review:
    if now.utcoffset() is None:
        raise ValueError("review requires an instant")
    now = now.astimezone(UTC)
    with db.transaction():
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        row = db.execute(
            """SELECT o.revision,s.payload FROM owner o JOIN report_snapshot s ON s.owner_id=o.id
            WHERE o.id=%s AND s.digest=%s FOR SHARE OF o""",
            (report.owner_id, report.digest),
        ).fetchone()
        if not row or row[1] != report.model_dump(mode="json", exclude={"digest"}):
            raise ValueError("unknown or altered report")
        return _queue(db, report, now, row[0])


def _closing_marks(closing: Valuation) -> tuple[Mark, ...]:
    # T8 also cites historical flows. Only prices and FX need disambiguation:
    # portfolio lines link them directly; benchmarks use the latest eligible pair.
    marks = [p.price for p in closing.positions]
    marks.extend(p.fx for p in (*closing.positions, *closing.cash) if p.fx)
    benchmarks = {b.instrument_id for b in closing.benchmarks if b.unit_aud is not None}
    prices = {}
    rates = {}
    for observation in closing.observations:
        mark = observation.mark
        if mark.kind not in ("price", "fx"):
            marks.append(mark)
        elif mark.valid_until >= closing.cut.as_of:
            if mark.kind == "price" and mark.instrument_id in benchmarks:
                key = mark.instrument_id
                if key not in prices or prices[key].effective_at < mark.effective_at:
                    prices[key] = mark
            elif mark.kind == "fx" and (
                mark.currency not in rates
                or rates[mark.currency].effective_at < mark.effective_at
            ):
                rates[mark.currency] = mark
    for price in prices.values():
        marks.append(price)
        if price.currency in rates:
            marks.append(rates[price.currency])
    return tuple(marks)


def _queue(db: DB, report: Report, now: datetime, revision: int) -> Review:
    cut = report.cut
    owner = report.owner_id
    today = now.date()
    current = scope_at(db, owner, today, revision)
    mandate = current.mandate if current else None
    materiality = mandate.alert_materiality_aud if mandate else None
    validity = mandate.source_validity_days if mandate else None
    threshold = mandate.drawdown_review if mandate else None
    last, actions, statements = _history(db, owner, cut.scope, now)
    items = {}

    def add(
        kind,
        reason="",
        *,
        account=None,
        links=(),
        amount=None,
        currency=None,
        identity="",
    ):
        aud = amount if currency == "AUD" else None
        # Do not key on a report revision: a pin alone must not erase a deferral.
        key = uuid5(owner, f"{kind}:{reason}:{account}:{currency}:{links}:{identity}")
        action = actions.get(key)
        material = None if aud is None or materiality is None else aud >= materiality
        items[key] = Alert(
            key=key,
            kind=kind,
            reason=reason,
            account_id=account,
            evidence_ids=links,
            native_amount=amount,
            currency=currency,
            amount_aud=aud,
            material=material,
            action=action.action if action else None,
            until=action.until if action else None,
        )

    for (
        job,
        work,
        status,
        lease,
        error,
    ) in db.execute("""SELECT id,split_part(work_key,':',1),status,lease_until,last_error IS NOT NULL
        FROM job WHERE status<>'succeeded' AND completed_at IS NULL"""):
        failed = status == "failed" or error or (lease and lease <= now)
        add(
            ("failed_import" if work == "import" else "failed_job")
            if failed
            else "pending_job",
            status,
            links=(job,),
        )

    if (
        revision != cut.known_revision
        or cut.as_of > now
        or not current
        or current.revision != report.policy_version
    ):
        add("stale_source", "report_not_current")
    if current:
        for a in current.accounts:
            disposition = a.disposition(today)
            if a.id not in cut.scope and disposition not in ("mirror", "excluded"):
                add("reconciliation", "missing_account", account=a.id)
            elif a.id in cut.scope and disposition != "included":
                add("reconciliation", disposition, account=a.id)
    if validity is None:
        add("validity_unknown")
    max_age = (
        timedelta(days=min(validity, timedelta.max.days))
        if validity is not None
        else timedelta.max
    )
    if now - cut.as_of > max_age:
        add("stale_source", "report_expired")
    for digest in report.input_hashes:
        try:
            evidence.verify(db, digest)
        except (OSError, ValueError):
            add("stale_source", "evidence_unavailable")
            break

    closing = report.valuation
    recon = closing.reconciliation
    for account in cut.scope:
        statement = statements.get(account)
        if not statement:
            add("statement_unknown", account=account)
        elif statement.due_on <= today:
            add("statement_due", account=account, identity=statement.due_on)
    for check in recon.checks:
        links = (check.control_id,) if check.control_id else ()
        if check.statement_at and now - check.statement_at > max_age:
            add(
                "stale_source",
                "statement_expired",
                account=check.account_id,
                links=links,
            )
        if check.reason:
            currency = check.commodity if isinstance(check.commodity, str) else None
            add(
                "reconciliation",
                check.reason,
                account=check.account_id,
                links=links,
                currency=currency,
                amount=check.delta.copy_abs()
                if currency and check.delta is not None
                else None,
                identity=(check.dimension, check.commodity, check.basis, check.tranche),
            )
    for status in recon.statuses:
        seen = {c.reason for c in recon.checks if c.account_id == status.account_id}
        for reason in status.reasons:
            if reason not in seen:
                add(
                    "reconciliation",
                    reason,
                    account=status.account_id,
                    links=status.quarantines,
                )
    for exclusion in closing.exclusions:
        kind = "stale_source" if exclusion.reason.endswith("_stale") else "valuation"
        add(
            kind,
            exclusion.reason,
            account=exclusion.account_id,
            identity=exclusion.commodity,
        )
    if closing.nav_aud is None:
        add("valuation", "nav_unknown")
    netting = {}
    for mark in _closing_marks(closing):
        if mark.kind == "netting":
            netting[mark.account_id, mark.currency] = mark
        if mark.valid_until < now or now - mark.effective_at > max_age:
            add("stale_source", mark.kind, links=(mark.id,))
    for cash in closing.cash:
        if cash.shortfall is not None and cash.shortfall > 0:
            note = netting[cash.account_id, cash.currency]
            add(
                "cash_shortfall",
                account=cash.account_id,
                links=(note.id, note.control_id),
                currency=cash.currency,
                amount=cash.shortfall,
            )
        if cash.availability_reason in (
            "netting_stale",
            "netting_evidence_unavailable",
        ):
            add(
                "stale_source",
                cash.availability_reason,
                account=cash.account_id,
                currency=cash.currency,
            )

    def mark_gap(reason: str | None, instrument: ID, account: ID | None = None) -> None:
        if reason:
            kind = "valuation" if reason.endswith("_missing") else "stale_source"
            add(kind, reason, account=account, links=(instrument,))

    for benchmark in closing.benchmarks:
        mark_gap(benchmark.reason, benchmark.instrument_id)
    for position in closing.positions:
        mark_gap(position.weights_reason, position.instrument.id, position.account_id)

    drawdown = report.scorecard.drawdown
    if threshold is None or drawdown is None:
        add("drawdown_unknown")
    elif drawdown.copy_abs() >= threshold:
        add("drawdown", identity=(cut.scope, threshold))

    costs = budget(db, today)
    if costs.service.unknown_price:
        add(
            "budget_unknown",
            "unpriced",
            links=tuple(
                line.id
                for line in costs.lines
                if line.spend.category == "service" and line.reason
            ),
        )
    if costs.target is None or costs.ceiling is None:
        add("budget_unknown", "limits")
    if costs.exhausted:
        add("budget_exhausted", identity=costs.month)
    elif costs.above_target:
        add("budget_above_target", identity=costs.month)
    for renewal in costs.renewals:
        if renewal.due_on <= today:
            add("renewal_due", links=(renewal.obligation_id,), identity=renewal.due_on)
    local = now.astimezone(ZoneInfo("Australia/Sydney")).date()
    return Review(
        digest=report.digest,
        as_of=cut.as_of,
        now=now,
        budget=costs,
        statements=tuple(
            sorted(statements.values(), key=lambda s: (s.due_on, s.account_id))
        ),
        fy_end=date(local.year + (local.month > 6), 6, 30),
        last_review=last,
        items=tuple(sorted(items.values(), key=_priority)),
        all_clear=not items,
    )
