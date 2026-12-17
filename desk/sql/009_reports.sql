-- Explicit confirmations, not deductions from matching statement balances.
CREATE TABLE interval_review (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    account_id uuid NOT NULL,
    document_id uuid NOT NULL,
    locator text NOT NULL CHECK (length(btrim(locator))>0),
    stream text NOT NULL CHECK (stream IN ('capital','income','costs')),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at>starts_at),
    complete boolean NOT NULL CHECK (complete),
    digest text NOT NULL REFERENCES blob,
    UNIQUE (owner_id,revision),
    FOREIGN KEY (owner_id,revision) REFERENCES revision,
    FOREIGN KEY (owner_id,account_id) REFERENCES account (owner_id,id),
    FOREIGN KEY (owner_id,document_id) REFERENCES document (owner_id,id)
);
CREATE TRIGGER immutable_interval_review BEFORE UPDATE OR DELETE ON interval_review
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

CREATE TABLE benchmark_terms (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    mandate_revision bigint NOT NULL,
    instrument_id uuid NOT NULL,
    election_digest text NOT NULL REFERENCES blob,
    distribution_digest text NOT NULL REFERENCES blob,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
    UNIQUE (owner_id,revision),
    FOREIGN KEY (owner_id,revision) REFERENCES revision,
    FOREIGN KEY (owner_id,mandate_revision) REFERENCES mandate_version (owner_id,revision),
    FOREIGN KEY (owner_id,instrument_id) REFERENCES instrument (owner_id,id)
);
CREATE TRIGGER immutable_benchmark_terms BEFORE UPDATE OR DELETE ON benchmark_terms
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

CREATE TABLE report_snapshot (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    as_of timestamptz NOT NULL,
    scope uuid[] NOT NULL,
    digest text NOT NULL CHECK (digest ~ '^[a-f0-9]{64}$'),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
    UNIQUE (owner_id,digest),
    FOREIGN KEY (owner_id,revision) REFERENCES revision
);
CREATE TRIGGER immutable_report BEFORE UPDATE OR DELETE ON report_snapshot
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

-- Explicit review only. Rendering and recovery replays never advance a pin.
CREATE TABLE report_review (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    digest text NOT NULL,
    UNIQUE (owner_id,revision),
    FOREIGN KEY (owner_id,revision) REFERENCES revision,
    FOREIGN KEY (owner_id,digest) REFERENCES report_snapshot (owner_id,digest)
);
CREATE TRIGGER immutable_report_review BEFORE UPDATE OR DELETE ON report_review
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

-- Currentness is a property of the live owner, not of the pinned payload.
CREATE VIEW report_status AS
    SELECT s.owner_id,s.digest,s.revision,s.as_of,s.scope,
           s.revision < o.revision AS superseded
    FROM report_snapshot s JOIN owner o ON s.owner_id=o.id;
