CREATE TABLE blob (
    digest text PRIMARY KEY CHECK (digest ~ '^[a-f0-9]{64}$'),
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    retain_until date,
    unavailable_at timestamptz
);

CREATE TABLE document (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    account_id uuid NOT NULL,
    digest text NOT NULL REFERENCES blob,
    original_digest text REFERENCES blob CHECK (original_digest IS NULL OR original_digest <> digest),
    source_ref text NOT NULL,
    period daterange NOT NULL CHECK (NOT isempty(period) AND NOT lower_inf(period) AND NOT upper_inf(period)),
    basis text NOT NULL CHECK (basis IN ('settled','trade_date','pending','available')),
    zone text NOT NULL,
    issued date,
    observed timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    rights text NOT NULL,
    retain_until date,
    UNIQUE (owner_id, id),
    UNIQUE NULLS NOT DISTINCT (owner_id, account_id, digest, original_digest, source_ref,
                              period, basis, zone, issued, rights, retain_until),
    FOREIGN KEY (owner_id, account_id) REFERENCES account (owner_id, id)
);

CREATE TABLE capture (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    document_id uuid NOT NULL,
    parser_version text NOT NULL,
    mapping_version text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (owner_id, id),
    UNIQUE (owner_id, document_id, parser_version, mapping_version),
    FOREIGN KEY (owner_id, document_id) REFERENCES document (owner_id, id)
);

CREATE TABLE source_row (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    capture_id uuid NOT NULL,
    line integer NOT NULL CHECK (line > 0),
    locator text NOT NULL,
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[a-f0-9]{64}$'),
    UNIQUE (owner_id, id),
    UNIQUE (owner_id, capture_id, line),
    FOREIGN KEY (owner_id, capture_id) REFERENCES capture (owner_id, id)
);

CREATE TABLE import_preview (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    capture_id uuid NOT NULL,
    revision bigint NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (owner_id, id),
    UNIQUE (owner_id, capture_id, revision),
    FOREIGN KEY (owner_id, capture_id) REFERENCES capture (owner_id, id),
    FOREIGN KEY (owner_id, revision) REFERENCES revision
);

CREATE TABLE row_decision (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    preview_id uuid NOT NULL,
    row_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('header','candidate','control','corroboration','quarantine','error')),
    reason text,
    instrument_id uuid,
    match_id uuid,
    group_ref text,
    data jsonb,
    UNIQUE (owner_id, preview_id, row_id),
    FOREIGN KEY (owner_id, preview_id) REFERENCES import_preview (owner_id, id),
    FOREIGN KEY (owner_id, row_id) REFERENCES source_row (owner_id, id),
    FOREIGN KEY (owner_id, match_id) REFERENCES source_row (owner_id, id),
    FOREIGN KEY (owner_id, instrument_id) REFERENCES instrument (owner_id, id),
    CHECK ((status IN ('error','quarantine')) = (reason IS NOT NULL)),
    CHECK (status <> 'corroboration' OR match_id IS NOT NULL),
    CHECK (status NOT IN ('candidate','control','corroboration') OR data IS NOT NULL)
);

CREATE TABLE import_approval (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    preview_id uuid NOT NULL,
    revision bigint NOT NULL,
    UNIQUE (owner_id, id),
    UNIQUE (owner_id, preview_id),
    UNIQUE (owner_id, revision),
    FOREIGN KEY (owner_id, preview_id) REFERENCES import_preview (owner_id, id),
    FOREIGN KEY (owner_id, revision) REFERENCES revision
);
