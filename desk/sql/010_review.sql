-- One explicit obligation per UTC cash month; the bill consumes a reservation
-- without rewriting it. Renewals are reminders, never automatic purchases.
CREATE TABLE spend (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    obligation_id uuid NOT NULL,
    period date NOT NULL CHECK (extract(day FROM period)=1),
    billed boolean NOT NULL,
    replaces uuid,
    fx_id uuid,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
    CHECK (billed OR replaces IS NULL),
    UNIQUE (owner_id,revision),
    UNIQUE (owner_id,obligation_id,period,billed),
    UNIQUE (owner_id,obligation_id,period,id),
    FOREIGN KEY (owner_id,revision) REFERENCES revision,
    FOREIGN KEY (owner_id,obligation_id,period,replaces)
        REFERENCES spend (owner_id,obligation_id,period,id),
    FOREIGN KEY (owner_id,fx_id) REFERENCES market_observation (owner_id,id)
);
CREATE TRIGGER immutable_spend BEFORE UPDATE OR DELETE ON spend
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

-- T9's explicit pin and its owner actions commit together. Action snapshots
-- retain the observed cause and links even after the live exception resolves.
CREATE TABLE review_session (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    reviewed_at timestamptz NOT NULL,
    minutes integer NOT NULL CHECK (minutes >= 0),
    UNIQUE (owner_id,revision),
    FOREIGN KEY (owner_id,revision) REFERENCES report_review (owner_id,revision)
);
CREATE TRIGGER immutable_session BEFORE UPDATE OR DELETE ON review_session
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

CREATE TABLE review_action (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    alert_key uuid NOT NULL,
    action text NOT NULL CHECK (action IN ('dismiss','defer')),
    deferred_until timestamptz,
    alert jsonb NOT NULL CHECK (jsonb_typeof(alert)='object'),
    CHECK ((action='defer') = (deferred_until IS NOT NULL)),
    UNIQUE (owner_id,revision,alert_key),
    FOREIGN KEY (owner_id,revision) REFERENCES review_session (owner_id,revision)
);
CREATE TRIGGER immutable_review_action BEFORE UPDATE OR DELETE ON review_action
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();

CREATE TABLE statement_schedule (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL,
    revision bigint NOT NULL,
    account_id uuid NOT NULL,
    due_on date NOT NULL,
    UNIQUE (owner_id,revision,account_id),
    FOREIGN KEY (owner_id,revision) REFERENCES review_session (owner_id,revision),
    FOREIGN KEY (owner_id,account_id) REFERENCES account (owner_id,id)
);
CREATE TRIGGER immutable_statement_schedule BEFORE UPDATE OR DELETE ON statement_schedule
    FOR EACH ROW EXECUTE FUNCTION immutable_journal();
