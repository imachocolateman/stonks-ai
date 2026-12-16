"""Private mandate snapshots and security identities, on one owner revision clock."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self

from psycopg.errors import ExclusionViolation, ForeignKeyViolation, UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.range import DateRange
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from desk.db import DB, ID


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


def _exact(value: object) -> Decimal:
    if isinstance(value, str):
        try:
            value = Decimal(value)
        except ArithmeticError as exc:
            raise ValueError("expected decimal string") from exc
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected finite decimal string")
    if value.as_tuple().exponent < -18 or value.adjusted() >= 20:
        raise ValueError("excess precision")
    return value


Exact = Annotated[Decimal, BeforeValidator(_exact)]
Text = Annotated[str, Field(min_length=1, pattern=r"^\S(?:.*\S)?$")]
Venue = Annotated[str, Field(pattern="^[A-Z0-9]{4}$")]


class Interval(_Record):
    start: date
    end: date | None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end is not None and self.start >= self.end:
            raise ValueError("empty or reversed interval")
        return self

    def dates(self) -> DateRange:
        return DateRange(self.start, self.end)

    @classmethod
    def from_dates(cls, dates: DateRange) -> Self:
        return cls(start=dates.lower, end=dates.upper)


class Mandate(_Record):
    residency: Literal["au_resident", "non_resident", "unknown"]
    income_definition: Literal["rolling_12m_after_tax", "unknown"]
    source_validity_days: Annotated[int, Field(ge=0)] | None
    review_minutes: Annotated[int, Field(ge=1, le=60)] | None
    monthly_target_aud: Annotated[Exact, Field(ge=0)] | None
    monthly_ceiling_aud: Annotated[Exact, Field(ge=0)] | None
    income_target_aud: Annotated[Exact, Field(gt=0)] | None = None
    stretch_target_aud: Annotated[Exact, Field(gt=0)] | None = None
    drawdown_review: Annotated[Exact, Field(gt=0, le=1)] | None = None
    alert_materiality_aud: Annotated[Exact, Field(ge=0)] | None = None
    portfolio_benchmark_id: ID | None = None
    active_benchmark_id: ID | None = None

    @model_validator(mode="after")
    def ordered_targets(self) -> Self:
        for low, high in (
            (self.monthly_target_aud, self.monthly_ceiling_aud),
            (self.income_target_aud, self.stretch_target_aud),
        ):
            if low is not None and high is not None and low > high:
                raise ValueError("targets out of order")
        return self


class Ownership(_Record):
    status: Literal["verified_sole", "joint", "entity", "unknown", "unverified"]
    effective: Interval
    evidence_id: ID | None
    share: Annotated[Exact, Field(gt=0, le=1)] | None

    @model_validator(mode="after")
    def evidenced(self) -> Self:
        if self.status == "verified_sole" and (
            self.evidence_id is None or self.share != 1
        ):
            raise ValueError("sole ownership requires evidence and a full share")
        return self


class Account(_Record):
    id: ID
    provider: Text
    entity: Text
    product: Text
    private_key: ID
    masked_label: Text
    mode: Literal["real"]
    kind: Literal["native", "mirror"]
    coverage: Interval | None
    exclusion_reason: Text | None
    ownership: Ownership

    def disposition(self, on: date) -> str:
        """Admission to scope only; quantity and cash still require reconciliation."""
        if self.kind == "mirror":
            return "mirror"
        if self.exclusion_reason is not None:
            return "excluded"
        if (
            self.ownership.status != "verified_sole"
            or on not in self.ownership.effective.dates()
        ):
            return "unverified"
        if self.coverage is None or on not in self.coverage.dates():
            return "missing_coverage"
        return "included"


class Instrument(_Record):
    id: ID
    issuer_id: ID
    security_class: Text
    kind: Text
    quote_currency: Literal["AUD", "USD"]
    quote_unit: Text
    multiplier: Exact = Field(gt=0)


class _AliasKey(_Record):
    namespace: Text
    venue: Venue | None
    value: Text


class Alias(_AliasKey):
    owner_id: ID
    known_revision: int | None = Field(default=None, ge=0)


class AliasAssignment(_AliasKey):
    id: ID
    instrument_id: ID
    effective: Interval
    supersedes: ID | None = None

    @model_validator(mode="after")
    def ticker_venue(self) -> Self:
        if self.namespace == "ticker" and self.venue is None:
            raise ValueError("ticker assignment requires a venue")
        return self


class Restriction(_Record):
    instrument_id: ID
    effective: Interval
    status: Literal["restricted", "cleared", "unknown"]
    evidence_id: ID | None

    @model_validator(mode="after")
    def evidenced(self) -> Self:
        if self.status != "unknown" and self.evidence_id is None:
            raise ValueError("restriction status requires evidence")
        return self


class _Snapshot(_Record):
    owner_id: ID
    effective: Interval
    mandate: Mandate
    accounts: tuple[Account, ...]
    restrictions: tuple[Restriction, ...]


class MandateDraft(_Snapshot):
    expected_revision: int = Field(ge=0)
    instruments: tuple[Instrument, ...] = ()
    aliases: tuple[AliasAssignment, ...] = ()


class Scope(_Snapshot):
    revision: int


@contextmanager
def next_revision(db: DB, owner_id: ID, expected_revision: int) -> Iterator[int]:
    """Fence and commit owner-scoped changes together, including non-mandate work."""
    with db.transaction():
        row = db.execute(
            """UPDATE owner SET revision = revision + 1
            WHERE id = %s AND revision = %s RETURNING revision""",
            (owner_id, expected_revision),
        ).fetchone()
        if row is None:
            raise ValueError("unknown owner or stale revision")
        revision = row[0]
        db.execute(
            "INSERT INTO revision (owner_id, revision) VALUES (%s, %s)",
            (owner_id, revision),
        )
        yield revision


def _record_account(db: DB, owner_id: ID, revision: int, account: Account) -> None:
    data = dict(
        owner_id=owner_id,
        revision=revision,
        **account.model_dump(),
        **account.ownership.model_dump(),
    )
    db.execute(
        """INSERT INTO account (id, owner_id, provider, entity, product, private_key, mode, kind)
        VALUES (%(id)s, %(owner_id)s, %(provider)s, %(entity)s, %(product)s, %(private_key)s, %(mode)s, %(kind)s)
        ON CONFLICT (id) DO NOTHING""",
        data,
    )
    # A stable ID cannot be rebound to another account, product or mirror type.
    data["effective"] = account.ownership.effective.dates()
    data["coverage"] = account.coverage.dates() if account.coverage else None
    result = db.execute(
        """INSERT INTO ownership_version (owner_id, revision, account_id, masked_label,
            coverage, exclusion_reason, effective, status, evidence_id, share)
        SELECT owner_id, %(revision)s, id, %(masked_label)s, %(coverage)s, %(exclusion_reason)s,
               %(effective)s, %(status)s, %(evidence_id)s, %(share)s FROM account
        WHERE id = %(id)s AND owner_id = %(owner_id)s AND provider = %(provider)s
          AND entity = %(entity)s AND product = %(product)s AND private_key = %(private_key)s
          AND mode = %(mode)s AND kind = %(kind)s""",
        data,
    )
    if result.rowcount != 1:
        raise ValueError("account identity changed")


def _record_aliases(
    db: DB, owner_id: ID, revision: int, aliases: tuple[AliasAssignment, ...]
) -> None:
    # Close all explicitly replaced knowledge intervals before checking new ones.
    for assignment in aliases:
        if assignment.supersedes is not None:
            result = db.execute(
                """UPDATE alias SET superseded_at = %s
                WHERE owner_id = %s AND id = %s AND superseded_at IS NULL""",
                (revision, owner_id, assignment.supersedes),
            )
            if result.rowcount != 1:
                raise ValueError("alias predecessor not current")
    for assignment in aliases:
        db.execute(
            """INSERT INTO alias (id, owner_id, revision, namespace, venue, value,
                    instrument_id, effective, supersedes)
                VALUES (%(id)s, %(owner_id)s, %(revision)s, %(namespace)s, %(venue)s,
                    %(value)s, %(instrument_id)s, %(effective)s, %(supersedes)s)""",
            assignment.model_dump()
            | {
                "owner_id": owner_id,
                "revision": revision,
                "effective": assignment.effective.dates(),
            },
        )


def onboard(db: DB, draft: MandateDraft) -> int:
    """Append a dated policy and account snapshot plus explicit identity changes."""
    # Database detail can contain private account keys, dates and symbols.
    try:
        return _append_snapshot(db, MandateDraft.model_validate(draft))
    except ExclusionViolation:
        raise ValueError("overlapping alias or restriction intervals") from None
    except (ForeignKeyViolation, UniqueViolation):
        raise ValueError("duplicate or unknown identity") from None


def _append_snapshot(db: DB, draft: MandateDraft) -> int:
    owner_id = draft.owner_id
    with db.transaction():
        if draft.expected_revision == 0:
            db.execute(
                "INSERT INTO owner (id) VALUES (%s) ON CONFLICT DO NOTHING", (owner_id,)
            )
        with next_revision(db, owner_id, draft.expected_revision) as revision:
            key = {"owner_id": owner_id, "revision": revision}
            for instrument in draft.instruments:
                db.execute(
                    """INSERT INTO instrument (id, owner_id, revision, issuer_id, security_class,
                        kind, quote_currency, quote_unit, multiplier)
                    VALUES (%(id)s, %(owner_id)s, %(revision)s, %(issuer_id)s, %(security_class)s,
                        %(kind)s, %(quote_currency)s, %(quote_unit)s, %(multiplier)s)""",
                    key | instrument.model_dump(),
                )
            db.execute(
                """INSERT INTO mandate_version (owner_id, revision, effective, residency,
                    income_definition, income_target_aud, stretch_target_aud, drawdown_review,
                    alert_materiality_aud, source_validity_days, review_minutes, monthly_target_aud,
                    monthly_ceiling_aud, portfolio_benchmark_id, active_benchmark_id)
                VALUES (%(owner_id)s, %(revision)s, %(effective)s, %(residency)s,
                    %(income_definition)s, %(income_target_aud)s, %(stretch_target_aud)s,
                    %(drawdown_review)s, %(alert_materiality_aud)s, %(source_validity_days)s,
                    %(review_minutes)s, %(monthly_target_aud)s, %(monthly_ceiling_aud)s,
                    %(portfolio_benchmark_id)s, %(active_benchmark_id)s)""",
                key
                | draft.mandate.model_dump()
                | {"effective": draft.effective.dates()},
            )
            for account in draft.accounts:
                _record_account(db, owner_id, revision, account)
            for restriction in draft.restrictions:
                db.execute(
                    """INSERT INTO restriction (owner_id, revision, instrument_id, effective, status, evidence_id)
                    VALUES (%(owner_id)s, %(revision)s, %(instrument_id)s, %(effective)s, %(status)s, %(evidence_id)s)""",
                    key
                    | restriction.model_dump()
                    | {"effective": restriction.effective.dates()},
                )
            _record_aliases(db, owner_id, revision, draft.aliases)
            return revision


def scope_at(db: DB, owner_id: ID, on: date, known_revision: int) -> Scope | None:
    with db.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            """SELECT * FROM mandate_version WHERE owner_id = %s AND effective @> %s
            AND revision <= %s ORDER BY revision DESC LIMIT 1""",
            (owner_id, on, known_revision),
        ).fetchone()
        if not row:
            return None
        revision = row["revision"]
        mandate = Mandate(**{name: row[name] for name in Mandate.model_fields})
        accounts = []
        for item in cursor.execute(
            """SELECT a.id, a.provider, a.entity, a.product, a.private_key,
                a.mode, a.kind, v.masked_label, v.coverage, v.exclusion_reason, v.status,
                v.effective, v.evidence_id, v.share
            FROM ownership_version v JOIN account a ON (v.owner_id, v.account_id) = (a.owner_id, a.id)
            WHERE v.owner_id = %s AND v.revision = %s ORDER BY a.id""",
            (owner_id, revision),
        ):
            ownership = Ownership(
                status=item.pop("status"),
                effective=Interval.from_dates(item.pop("effective")),
                evidence_id=item.pop("evidence_id"),
                share=item.pop("share"),
            )
            if item["coverage"] is not None:
                item["coverage"] = Interval.from_dates(item["coverage"])
            accounts.append(Account(**item, ownership=ownership))
        restrictions = tuple(
            Restriction(
                instrument_id=r["instrument_id"],
                status=r["status"],
                evidence_id=r["evidence_id"],
                effective=Interval.from_dates(r["effective"]),
            )
            for r in cursor.execute(
                """SELECT instrument_id, effective, status, evidence_id FROM restriction
                WHERE owner_id = %s AND revision = %s AND effective @> %s ORDER BY instrument_id""",
                (owner_id, revision, on),
            )
        )
    return Scope(
        owner_id=owner_id,
        revision=revision,
        effective=Interval.from_dates(row["effective"]),
        mandate=mandate,
        accounts=tuple(accounts),
        restrictions=restrictions,
    )


def resolve(db: DB, alias: Alias, on: date) -> ID | None:
    """A query without a venue must still identify exactly one instrument."""
    rows = db.execute(
        """SELECT DISTINCT instrument_id FROM alias
        WHERE owner_id = %(owner_id)s AND namespace = %(namespace)s AND value = %(value)s
          AND (%(venue)s::text IS NULL OR venue = %(venue)s) AND effective @> %(on)s
          AND CASE WHEN %(known_revision)s::bigint IS NULL THEN superseded_at IS NULL
                   ELSE int8range(revision, superseded_at) @> %(known_revision)s::bigint END
        LIMIT 2""",
        alias.model_dump() | {"on": on},
    ).fetchall()
    return rows[0][0] if len(rows) == 1 else None
