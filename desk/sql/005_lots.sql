-- Lots and allocations project from immutable events, never mutable balances.
-- A replacement keeps its logical origin but cites its own statement row.
ALTER TABLE event ADD COLUMN amendment_id uuid UNIQUE,
    ADD FOREIGN KEY (owner_id, amendment_id) REFERENCES source_row (owner_id, id),
    ADD CHECK ((amendment_id IS NOT NULL) = (version > 1 AND NOT voided));

CREATE OR REPLACE VIEW evidence_link AS
    SELECT owner_id, logical_id, logical_id AS row_id, revision, 'origin' AS role
    FROM event WHERE version = 1
    UNION ALL
    SELECT owner_id, logical_id, amendment_id, revision, 'amendment'
    FROM event WHERE amendment_id IS NOT NULL
    UNION ALL
    SELECT owner_id, execution_id, logical_id, revision, 'corroboration'
    FROM event WHERE version = 1 AND execution_id IS NOT NULL
    UNION ALL
    -- Corroboration can be posted before its amendment. The origin link
    -- is known only once both have been posted.
    SELECT j.owner_id, coalesce(e.logical_id,j.match_id), j.row_id,
           greatest(j.revision,e.revision), 'corroboration'
    FROM journal_row j LEFT JOIN event e ON e.amendment_id=j.match_id
    WHERE j.status = 'corroboration';

ALTER TABLE posting DROP CONSTRAINT posting_compartment_check,
    DROP CONSTRAINT posting_check1,
    ADD CHECK (compartment IN (
        'units','settled','unsettled','opening_equity','external_capital','expense','market','fx_clearing',
        'transformation','income','withholding','drp_clearing','classification','basis_adjustment','memo'
    )),
    ADD CHECK (compartment IN ('market','opening_equity') OR
        (compartment IN ('units','transformation')) = (instrument_id IS NOT NULL));
