CREATE EXTENSION IF NOT EXISTS btree_gist;

-- NUMERIC(p,s) would silently round before applying checks.
CREATE DOMAIN desk_decimal AS numeric
    CHECK (abs(VALUE) < 1e20 AND scale(VALUE) <= 18);

CREATE TABLE owner (
    id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0)
);
CREATE UNIQUE INDEX one_owner ON owner ((true));

CREATE TABLE revision (
    owner_id uuid NOT NULL REFERENCES owner,
    revision bigint NOT NULL CHECK (revision > 0),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (owner_id, revision)
);

CREATE TABLE instrument (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    issuer_id uuid NOT NULL,
    security_class text NOT NULL,
    kind text NOT NULL,
    quote_currency text NOT NULL CHECK (quote_currency IN ('AUD', 'USD')),
    quote_unit text NOT NULL,
    multiplier desk_decimal NOT NULL CHECK (multiplier > 0),
    UNIQUE (owner_id, id),
    FOREIGN KEY (owner_id, revision) REFERENCES revision
);

CREATE TABLE alias (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    instrument_id uuid NOT NULL,
    namespace text NOT NULL,
    venue text CHECK (venue ~ '^[A-Z0-9]{4}$'),
    value text NOT NULL,
    effective daterange NOT NULL CHECK (NOT isempty(effective) AND NOT lower_inf(effective)),
    revision bigint NOT NULL,
    supersedes uuid UNIQUE,
    superseded_at bigint CHECK (superseded_at > revision),
    UNIQUE (owner_id, id),
    FOREIGN KEY (owner_id, instrument_id) REFERENCES instrument (owner_id, id),
    FOREIGN KEY (owner_id, revision) REFERENCES revision,
    FOREIGN KEY (owner_id, supersedes) REFERENCES alias (owner_id, id),
    FOREIGN KEY (owner_id, superseded_at) REFERENCES revision,
    CHECK (namespace <> 'ticker' OR venue IS NOT NULL),
    EXCLUDE USING gist (
        owner_id WITH =, namespace WITH =, (coalesce(venue,'')) WITH =, value WITH =,
        effective WITH &&, (int8range(revision, superseded_at)) WITH &&
    )
);

CREATE TABLE mandate_version (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    effective daterange NOT NULL CHECK (NOT isempty(effective) AND NOT lower_inf(effective)),
    residency text NOT NULL CHECK (residency IN ('au_resident','non_resident','unknown')),
    income_definition text NOT NULL CHECK (income_definition IN ('rolling_12m_after_tax','unknown')),
    income_target_aud desk_decimal CHECK (income_target_aud > 0),
    stretch_target_aud desk_decimal CHECK (stretch_target_aud > 0 AND stretch_target_aud >= income_target_aud),
    drawdown_review desk_decimal CHECK (drawdown_review > 0 AND drawdown_review <= 1),
    alert_materiality_aud desk_decimal CHECK (alert_materiality_aud >= 0),
    source_validity_days integer CHECK (source_validity_days >= 0),
    review_minutes integer CHECK (review_minutes BETWEEN 1 AND 60),
    monthly_target_aud desk_decimal CHECK (monthly_target_aud >= 0),
    monthly_ceiling_aud desk_decimal CHECK (monthly_ceiling_aud >= 0 AND monthly_ceiling_aud >= monthly_target_aud),
    portfolio_benchmark_id uuid,
    active_benchmark_id uuid,
    UNIQUE (owner_id, revision),
    FOREIGN KEY (owner_id, revision) REFERENCES revision,
    FOREIGN KEY (owner_id, portfolio_benchmark_id) REFERENCES instrument (owner_id, id),
    FOREIGN KEY (owner_id, active_benchmark_id) REFERENCES instrument (owner_id, id)
);

CREATE TABLE account (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES owner,
    provider text NOT NULL,
    entity text NOT NULL,
    product text NOT NULL,
    private_key uuid NOT NULL,
    mode text NOT NULL CHECK (mode = 'real'),
    kind text NOT NULL CHECK (kind IN ('native','mirror')),
    UNIQUE (owner_id, id),
    UNIQUE (owner_id, provider, entity, private_key)
);

CREATE TABLE ownership_version (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    account_id uuid NOT NULL,
    masked_label text NOT NULL,
    coverage daterange CHECK (NOT isempty(coverage) AND NOT lower_inf(coverage)),
    exclusion_reason text,
    effective daterange NOT NULL CHECK (NOT isempty(effective) AND NOT lower_inf(effective)),
    status text NOT NULL CHECK (status IN ('verified_sole','joint','entity','unknown','unverified')),
    evidence_id uuid,
    share desk_decimal CHECK (share > 0 AND share <= 1),
    CHECK (status <> 'verified_sole' OR (evidence_id IS NOT NULL AND share IS NOT DISTINCT FROM 1)),
    UNIQUE (owner_id, revision, account_id),
    FOREIGN KEY (owner_id, revision) REFERENCES mandate_version (owner_id, revision),
    FOREIGN KEY (owner_id, account_id) REFERENCES account (owner_id, id)
);

CREATE TABLE restriction (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    instrument_id uuid NOT NULL,
    effective daterange NOT NULL CHECK (NOT isempty(effective) AND NOT lower_inf(effective)),
    status text NOT NULL CHECK (status IN ('restricted','cleared','unknown')),
    evidence_id uuid CHECK (status = 'unknown' OR evidence_id IS NOT NULL),
    FOREIGN KEY (owner_id, revision) REFERENCES mandate_version (owner_id, revision),
    FOREIGN KEY (owner_id, instrument_id) REFERENCES instrument (owner_id, id),
    EXCLUDE USING gist (owner_id WITH =, revision WITH =, instrument_id WITH =, effective WITH &&)
);
