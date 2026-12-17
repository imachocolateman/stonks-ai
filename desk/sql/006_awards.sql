-- Award states and transfer matches, like lots, are projections of immutable
-- source-linked events. Only delivery posts units; its value is not cash.
ALTER TABLE posting DROP CONSTRAINT posting_compartment_check,
    DROP CONSTRAINT posting_check1,
    ADD CHECK (compartment IN (
        'units','settled','unsettled','opening_equity','external_capital','expense','market','fx_clearing',
        'transformation','income','withholding','drp_clearing','classification','basis_adjustment','memo',
        'transit','award_memo','award_control','compensation','compensation_value'
    )),
    ADD CHECK (compartment IN ('market','opening_equity','transit') OR
        (compartment IN ('units','transformation','award_memo','award_control','compensation'))
            = (instrument_id IS NOT NULL));
