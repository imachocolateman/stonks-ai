CREATE TABLE job (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    work_key text NOT NULL UNIQUE CHECK (work_key <> ''),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
    lease_until timestamptz,
    retry_at timestamptz,
    checkpoint jsonb,
    -- Only a terminal domain transaction sets this, atomically with its effects.
    completed_at timestamptz,
    last_error text,
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK (status = 'queued' OR retry_at IS NULL),
    CHECK (status <> 'queued' OR attempts < 3),
    CHECK (status <> 'failed' OR (attempts = 3 AND last_error IS NOT NULL)),
    CHECK (status <> 'succeeded' OR completed_at IS NOT NULL),
    CHECK (completed_at IS NULL OR status IN ('running', 'succeeded'))
);
