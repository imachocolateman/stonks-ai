-- Controls stay on their immutable posted source rows. Decisions never edit them
-- or post a balancing line. Each bridge covers one row's key and basis.
CREATE TABLE gap_resolution (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    account_id uuid NOT NULL,
    revision bigint NOT NULL,
    action text NOT NULL CHECK (action IN ('acknowledge','exclude','correct','add_evidence')),
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at >= starts_at),
    control_id uuid,
    evidence_id uuid,
    complete boolean NOT NULL CHECK (complete = (action = 'add_evidence')),
    UNIQUE (owner_id, revision),
    FOREIGN KEY (owner_id, revision) REFERENCES revision,
    FOREIGN KEY (owner_id, account_id) REFERENCES account (owner_id, id),
    FOREIGN KEY (owner_id, control_id) REFERENCES source_row (owner_id, id),
    FOREIGN KEY (owner_id, evidence_id) REFERENCES source_row (owner_id, id),
    CHECK ((action IN ('correct','add_evidence')) = (control_id IS NOT NULL)),
    CHECK ((control_id IS NULL) = (evidence_id IS NULL)),
    CHECK (control_id <> evidence_id),
    CHECK (action <> 'add_evidence' OR starts_at < ends_at),
    CHECK (action <> 'correct' OR starts_at = ends_at)
);
CREATE UNIQUE INDEX one_control_successor ON gap_resolution (owner_id,control_id)
    WHERE action='correct';
CREATE TRIGGER immutable_resolution BEFORE UPDATE OR DELETE ON gap_resolution
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();
