-- A correction appends a new owner revision for the same observation key.
-- The reviewed payload preserves decimal strings, offsets and entire weight sets.
CREATE TABLE market_observation (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    kind text NOT NULL CHECK (kind IN ('price','fx','weights','sleeve','netting')),
    instrument_id uuid,
    account_id uuid,
    control_id uuid,
    currency text CHECK (currency IN ('AUD','USD')),
    effective_at timestamptz NOT NULL,
    available_at timestamptz NOT NULL,
    valid_until timestamptz NOT NULL CHECK (valid_until >= effective_at),
    digest text NOT NULL REFERENCES blob,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    UNIQUE (owner_id,id),
    UNIQUE NULLS NOT DISTINCT (owner_id,revision,kind,instrument_id,account_id,currency,effective_at),
    FOREIGN KEY (owner_id,revision) REFERENCES revision,
    FOREIGN KEY (owner_id,instrument_id) REFERENCES instrument (owner_id,id),
    FOREIGN KEY (owner_id,account_id) REFERENCES account (owner_id,id),
    FOREIGN KEY (owner_id,control_id) REFERENCES source_row (owner_id,id),
    CHECK ((instrument_id IS NOT NULL) = (kind IN ('price','weights','sleeve'))),
    CHECK ((account_id IS NOT NULL) = (kind IN ('sleeve','netting'))),
    CHECK ((control_id IS NOT NULL) = (kind = 'netting')),
    CHECK ((currency IS NOT NULL) = (kind IN ('price','fx','netting'))),
    CHECK (kind <> 'fx' OR currency = 'USD')
);
CREATE TRIGGER immutable_observation BEFORE UPDATE OR DELETE ON market_observation
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();
