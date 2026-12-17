-- One terminal marker promotes the entire approved decision set, including
-- controls and quarantines. The approval itself never changes balances.
CREATE TABLE journal_batch (
    batch_id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    -- Only an explicit reviewed replacement may retire a seed as it posts.
    replaced_opening_id uuid UNIQUE,
    reason text CHECK (length(btrim(reason)) > 0),
    CHECK ((replaced_opening_id IS NULL) = (reason IS NULL)),
    UNIQUE (owner_id, batch_id),
    UNIQUE (owner_id, revision),
    FOREIGN KEY (owner_id, batch_id) REFERENCES import_approval (owner_id, id),
    FOREIGN KEY (owner_id, revision) REFERENCES revision
);

CREATE VIEW journal_row AS
    SELECT j.owner_id, j.batch_id, j.revision, d.row_id, d.status, d.reason, d.match_id
    FROM journal_batch j JOIN import_approval a ON a.id=j.batch_id
    JOIN row_decision d ON (d.owner_id,d.preview_id)=(a.owner_id,a.preview_id);

CREATE TABLE event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    account_id uuid NOT NULL,
    batch_id uuid NOT NULL,
    group_ref text NOT NULL,
    -- The approved origin row is the stable logical identity, not a run ID.
    logical_id uuid NOT NULL,
    revision bigint NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    predecessor uuid UNIQUE,
    previous_version integer GENERATED ALWAYS AS (version - 1) STORED,
    reason text CHECK (length(btrim(reason)) > 0),
    voided boolean NOT NULL DEFAULT false,
    instrument_id uuid,
    movement jsonb NOT NULL CHECK (jsonb_typeof(movement) = 'object' AND movement ? 'details'),
    execution_id uuid,
    line_count integer NOT NULL,
    UNIQUE (owner_id, id),
    UNIQUE (owner_id, id, account_id),
    UNIQUE (owner_id, logical_id, version),
    UNIQUE (owner_id, logical_id, version, id),
    FOREIGN KEY (owner_id, account_id) REFERENCES account (owner_id, id),
    FOREIGN KEY (owner_id, batch_id) REFERENCES journal_batch (owner_id, batch_id),
    FOREIGN KEY (owner_id, logical_id) REFERENCES source_row (owner_id, id),
    FOREIGN KEY (owner_id, execution_id) REFERENCES source_row (owner_id, id),
    FOREIGN KEY (owner_id, revision) REFERENCES revision,
    FOREIGN KEY (owner_id, instrument_id) REFERENCES instrument (owner_id, id),
    FOREIGN KEY (owner_id, logical_id, previous_version, predecessor)
        REFERENCES event (owner_id, logical_id, version, id),
    CHECK ((predecessor IS NULL) = (version = 1)),
    CHECK ((reason IS NULL) = (version = 1)),
    CHECK ((voided AND version > 1 AND line_count = 0) OR (NOT voided AND line_count >= 2)),
    CHECK ((execution_id IS NOT NULL) = (movement #>> '{details,kind}' = 'settlement'))
);

ALTER TABLE journal_batch ADD FOREIGN KEY (owner_id, replaced_opening_id)
    REFERENCES event (owner_id, id);

-- A settlement is also evidence for its execution. Later corroborations
-- acquire their own knowledge revision, without touching earlier versions.
CREATE VIEW evidence_link AS
    SELECT owner_id, logical_id, logical_id AS row_id, revision, 'origin' AS role
    FROM event WHERE version = 1
    UNION ALL
    SELECT owner_id, execution_id, logical_id, revision, 'corroboration'
    FROM event WHERE version = 1 AND execution_id IS NOT NULL
    UNION ALL
    SELECT owner_id, match_id, row_id, revision, 'corroboration'
    FROM journal_row WHERE status = 'corroboration';

CREATE TABLE posting (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    event_id uuid NOT NULL,
    account_id uuid NOT NULL,
    line integer NOT NULL CHECK (line > 0),
    compartment text NOT NULL CHECK (compartment IN (
        'units','settled','unsettled','opening_equity','external_capital','expense','market','fx_clearing'
    )),
    currency text CHECK (currency IN ('AUD','USD')),
    instrument_id uuid,
    -- Net settlement can be wider than either exact input.
    delta numeric NOT NULL CHECK (scale(delta) <= 18 AND abs(delta) < 2e20),
    UNIQUE (owner_id, event_id, line),
    FOREIGN KEY (owner_id, event_id, account_id) REFERENCES event (owner_id, id, account_id),
    FOREIGN KEY (owner_id, instrument_id) REFERENCES instrument (owner_id, id),
    CHECK (num_nonnulls(currency, instrument_id) = 1),
    CHECK (compartment IN ('market', 'opening_equity') OR
           (compartment = 'units') = (instrument_id IS NOT NULL))
);

CREATE FUNCTION check_event_balance() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    target uuid;
BEGIN
    IF TG_TABLE_NAME = 'posting' THEN target := NEW.event_id; ELSE target := NEW.id; END IF;
    IF (SELECT count(*) FROM posting WHERE owner_id=NEW.owner_id AND event_id=target)
         <> (SELECT line_count FROM event WHERE id=target)
       OR EXISTS (SELECT FROM posting WHERE owner_id=NEW.owner_id AND event_id=target
                  GROUP BY currency, instrument_id HAVING sum(delta) <> 0) THEN
        RAISE EXCEPTION 'journal balance or line count violation' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER balanced_event AFTER INSERT ON event
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_event_balance();
CREATE CONSTRAINT TRIGGER balanced_posting AFTER INSERT ON posting
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_event_balance();

CREATE FUNCTION immutable_journal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable journal' USING ERRCODE='23514';
END $$;
CREATE TRIGGER immutable_batch BEFORE UPDATE OR DELETE ON journal_batch
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();
CREATE TRIGGER immutable_event BEFORE UPDATE OR DELETE ON event
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();
CREATE TRIGGER immutable_posting BEFORE UPDATE OR DELETE ON posting
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();
CREATE TRIGGER immutable_journal_checkpoint BEFORE UPDATE OR DELETE ON job
    FOR EACH ROW WHEN (OLD.work_key LIKE 'journal:%' AND OLD.status='succeeded')
    EXECUTE FUNCTION immutable_journal();
