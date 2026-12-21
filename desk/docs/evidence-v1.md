# Accountant evidence · `desk.evidence/1`

This is an owner-initiated export of actual activity for **human review**. It is
not a tax calculation, an expense sheet, a transmission protocol or a proposed
trade. Do not feed the files into a generic expense importer. Nothing here
opens, changes or requires Tax Assistant. There is no automatic import,
confirmation or lodgement. `tax_estimate` is always null, in **every** year.

## Produce and inspect

Run locally on encrypted storage. `snapshot` is a persisted T9 `Report`,
not an arbitrary model or a request to refresh the journal. Choose a new
absolute directory under an existing owner-only directory outside any checkout.
Use a local filesystem supporting exclusive rename. For example, from `desk/`
with an existing connection, pinned report and `private_parent: Path`:

```python
from desk.exchange import export_actuals, verify_bundle

path = private_parent / "example-2024-25"
manifest = export_actuals(db, snapshot, "2024-25", path)
checked = verify_bundle(path, snapshot.owner_id, "2024-25")
assert checked.content_id == manifest.content_id
```

- Producer writes to an owner-only sibling, verifies it and publishes the whole
  directory without replacing a destination, then syncs the parent directory.
  If that final sync fails, the export reports failure but the published bundle
  may already exist. Verify it before retrying with a new destination.
  Directories use mode 0700 and files 0600. Do not move the bundle through a
  shared directory, source control or cloud sync. Preserve restrictive modes.
  Verify again before opening
  `review.html` locally or printing it. Keep printed copies private too.
- Default **index only**: `manifest.json`, `actuals.json`, `review.html`. No
  account numbers, free-text labels, raw plan IDs, local paths or provider
  references are needed for the index. IDs are pseudonyms, not anonymisation.
- `include=(digest,)` is fresh, explicit owner approval for one **entire**
  original, named by its lowercase SHA-256, with no extension. Inspect the
  actual bytes privately first for permissions, unrelated pages, identifiers
  and sensitive content; the exporter cannot inspect untranscribed material.
  Never approve a file containing TFNs, credentials, personal income or work
  material. Prefer the index. Missing, unverifiable, unrelated, duplicate,
  canonical-input and known mixed-scope files fail the request. Never execute
  files or treat an original as trusted because its hash matches.
- A `ValueError` means stop and review; do not repair checksums by hand. Hashes
  identify bytes, **not** authors, ownership or proof of consent. Compare the
  content ID with the producer over an independently trusted channel. Offline
  verification cannot authenticate the ledger, unseen originals or approvals.

## Reading the records

The owner, report digest, revision, policy version, report instant `as_of`,
knowledge timestamp `known_at` and July–June FY identify the cut. Source
availability is checked again when exporting; a lost file changes the gaps
and the ID. Re-exporting the same cut with identical availability and approvals
is deterministic. Never add two snapshots or count superseded versions twice.

- `ownership` is the report's account admission and dimension status, not an
  ownership ruling. `coverage` describes reconciliation at the report cut, not
  a certification of the FY. `coverage_unproven` stays visible. `partial_year`
  means the report stops before year-end. Unavailable is not zero.
- `accounts` lists in-scope UUIDs. Instrument, event, row and parcel references
  are opaque. Only `group: fy` contributes to movement controls;
  unmatched transfers are shown but excluded, as in the journal. Use the source
  date and named zone for grouping; retain any execution instant and original
  offset in seconds. Compare possible dates in Australia/Sydney. Ambiguous
  date-only rows or cross-year disagreements appear as `boundary_context` in
  either relevant year, never in the totals. This is a review flag, **not** a
  determination of tax dates. A still-incomplete source day can instead leave
  a `cut_ambiguous` journal gap until visible.
- `inventory_at` caps parcels at the earlier of the cut and Sydney midnight
  opening the next FY. Include a whole day ending at midnight, not a timed
  execution at that midnight. `prior_context` retains necessary earlier history;
  `origin_context` traces upstream parcels without counting the other account.
  `annual_context` retains classifications visible by the report cut and revision
  for payments in `fy` or `boundary_context`. A statement's issue date never
  creates FY activity. Classifications and basis adjustments are noncash. Follow
  `linked_id` to the payment, acquisition, execution or reciprocal transfer.
  As in T9, only the exact `return_of_capital` label is recognised. Other
  component labels remain unclassified. References are opaque: use the original to
  establish exact AMMA treatment, not a guessed tax category.
- Events carry one active version per `logical_id`, its event `id`, immediate
  `supersedes` ID if replaced, `current_source` and supporting row IDs. Match
  each to `sources` by `id`. `digest` identifies the canonical input; `original`
  identifies the original when supplied. `locator` is a line, or page/line and
  item within the original. `available` describes verification at export, not
  whether bytes travelled. `copy_approved` implies an included digest file.
- Native gross, signed quantity, fee and withholding are separate. Pair each
  leg with the next counterleg in its own commodity. Per-currency controls show
  signed changes in settled/unsettled cash and positive income, withholding and
  expense controls, **not additive measures**. DRP clearing is not spendable.
  `transaction_fx` explains an executed exchange. `reporting_fx` identifies a
  dated reporting observation by source ID, effective instant and evidence
  digest, never a tax conversion. USD rows outside the scorecard, including
  unverified accounts, use the same cut and revision, event visibility time
  and account or report validity limit. A dated rate does not verify a balance.
  AUD is identity. `gross_aud` is null with a reason for missing dated rates or
  no cash dimension. Never use today's rate.
- Follow `lineage` through acquisitions, splits, transfers and sales. Parcel
  IDs are logical event IDs. Remaining units or basis may be null; see the
  basis reason and `unresolved` pools, not a default FIFO assumption. Transit
  is not a second holding. Grant/tranche references and ESS evidence preserve
  restrictions and distinguish award actions from delivery. No taxable event
  is inferred. Consult the accountant about the outstanding gaps and the
  questions on the review page before using any figures.

## Wire contract

UTF-8, sorted keys, compact separators, no trailing newline, duplicate keys,
JSON floats or unknown fields. The reference canonical encoding is
`json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()`.
Decimal values are plain strings; dates are ISO dates, instants UTC `Z`.
`files` covers all files **except** the manifest, by basename, byte count and
SHA-256. `content_id` is SHA-256 of canonical manifest bytes **omitting** that
field. No arbitrary paths, extra members, symlinks or hardlinked files.

The following JSON Schema 2020-12 records are generated using
`Manifest.model_json_schema(mode="serialization")` and the same call on
`Actuals`. Enforce formats. Schema is necessary but not sufficient: use
`verify_bundle` for canonical encoding, the requested owner/FY, checksums,
relationships, cross-footing and byte-for-byte regenerated review HTML.

### manifest.json schema

```json
{
  "$defs": {
    "Account": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "format": "uuid",
          "title": "Id",
          "type": "string"
        },
        "ownership": {
          "enum": [
            "included",
            "mirror",
            "excluded",
            "unverified",
            "missing_scope",
            "missing_coverage"
          ],
          "title": "Ownership",
          "type": "string"
        },
        "quantity": {
          "enum": [
            "verified",
            "incomplete",
            "unavailable"
          ],
          "title": "Quantity",
          "type": "string"
        },
        "cash": {
          "enum": [
            "verified",
            "incomplete",
            "unavailable"
          ],
          "title": "Cash",
          "type": "string"
        },
        "history": {
          "enum": [
            "verified",
            "incomplete",
            "unavailable"
          ],
          "title": "History",
          "type": "string"
        },
        "basis": {
          "enum": [
            "verified",
            "incomplete",
            "unavailable"
          ],
          "title": "Basis",
          "type": "string"
        },
        "award": {
          "enum": [
            "verified",
            "incomplete",
            "unavailable"
          ],
          "title": "Award",
          "type": "string"
        },
        "gaps": {
          "items": {
            "anyOf": [
              {
                "enum": [
                  "difference",
                  "bridge_missing",
                  "missing_ledger",
                  "missing_control",
                  "cut_unknown",
                  "cut_ambiguous",
                  "basis_mismatch",
                  "conflict",
                  "independence_missing",
                  "evidence_unavailable",
                  "measure_unknown",
                  "pending_unknown",
                  "settled_unknown",
                  "precision_mismatch",
                  "settlement_unknown",
                  "settlement_overdue",
                  "transfer_unmatched"
                ],
                "type": "string"
              },
              {
                "enum": [
                  "selection_missing",
                  "ess_basis_unknown",
                  "opening_basis_unknown",
                  "aud_basis_unknown"
                ],
                "type": "string"
              },
              {
                "enum": [
                  "partial_year",
                  "boundary_uncertain",
                  "dated_fx_missing",
                  "history_unproven",
                  "pending_adjustment",
                  "compensation_value_missing",
                  "quarantine",
                  "owner_excluded",
                  "no_verified_assets",
                  "mirror",
                  "excluded",
                  "unverified",
                  "missing_scope",
                  "missing_coverage",
                  "residency_unknown",
                  "original_not_supplied",
                  "ess_review",
                  "coverage_unproven",
                  "transfer_context_missing",
                  "transfer_dependency",
                  "classification_review",
                  "no_fy_activity",
                  "fx_source_unavailable"
                ],
                "type": "string"
              }
            ]
          },
          "title": "Gaps",
          "type": "array"
        }
      },
      "required": [
        "id",
        "ownership",
        "quantity",
        "cash",
        "history",
        "basis",
        "award",
        "gaps"
      ],
      "title": "Account",
      "type": "object"
    },
    "File": {
      "additionalProperties": false,
      "properties": {
        "name": {
          "anyOf": [
            {
              "enum": [
                "actuals.json",
                "review.html"
              ],
              "type": "string"
            },
            {
              "pattern": "^[0-9a-f]{64}$",
              "type": "string"
            }
          ],
          "title": "Name"
        },
        "size": {
          "minimum": 0,
          "title": "Size",
          "type": "integer"
        },
        "sha256": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Sha256",
          "type": "string"
        }
      },
      "required": [
        "name",
        "size",
        "sha256"
      ],
      "title": "File",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "schema": {
      "const": "desk.evidence/1",
      "title": "Schema",
      "type": "string"
    },
    "owner_ref": {
      "format": "uuid",
      "title": "Owner Ref",
      "type": "string"
    },
    "fy": {
      "pattern": "^[0-9]{4}-[0-9]{2}$",
      "title": "Fy",
      "type": "string"
    },
    "revision": {
      "minimum": 0,
      "title": "Revision",
      "type": "integer"
    },
    "as_of": {
      "format": "date-time",
      "pattern": "Z$",
      "title": "As Of",
      "type": "string"
    },
    "known_at": {
      "format": "date-time",
      "pattern": "Z$",
      "title": "Known At",
      "type": "string"
    },
    "policy_version": {
      "anyOf": [
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Policy Version"
    },
    "report_digest": {
      "pattern": "^[0-9a-f]{64}$",
      "title": "Report Digest",
      "type": "string"
    },
    "ownership": {
      "items": {
        "$ref": "#/$defs/Account"
      },
      "title": "Ownership",
      "type": "array"
    },
    "residency": {
      "enum": [
        "au_resident",
        "non_resident",
        "unknown"
      ],
      "title": "Residency",
      "type": "string"
    },
    "coverage": {
      "enum": [
        "partial",
        "unavailable"
      ],
      "title": "Coverage",
      "type": "string"
    },
    "inventory_at": {
      "format": "date-time",
      "pattern": "Z$",
      "title": "Inventory At",
      "type": "string"
    },
    "gaps": {
      "items": {
        "anyOf": [
          {
            "enum": [
              "difference",
              "bridge_missing",
              "missing_ledger",
              "missing_control",
              "cut_unknown",
              "cut_ambiguous",
              "basis_mismatch",
              "conflict",
              "independence_missing",
              "evidence_unavailable",
              "measure_unknown",
              "pending_unknown",
              "settled_unknown",
              "precision_mismatch",
              "settlement_unknown",
              "settlement_overdue",
              "transfer_unmatched"
            ],
            "type": "string"
          },
          {
            "enum": [
              "selection_missing",
              "ess_basis_unknown",
              "opening_basis_unknown",
              "aud_basis_unknown"
            ],
            "type": "string"
          },
          {
            "enum": [
              "partial_year",
              "boundary_uncertain",
              "dated_fx_missing",
              "history_unproven",
              "pending_adjustment",
              "compensation_value_missing",
              "quarantine",
              "owner_excluded",
              "no_verified_assets",
              "mirror",
              "excluded",
              "unverified",
              "missing_scope",
              "missing_coverage",
              "residency_unknown",
              "original_not_supplied",
              "ess_review",
              "coverage_unproven",
              "transfer_context_missing",
              "transfer_dependency",
              "classification_review",
              "no_fy_activity",
              "fx_source_unavailable"
            ],
            "type": "string"
          }
        ]
      },
      "title": "Gaps",
      "type": "array"
    },
    "files": {
      "items": {
        "$ref": "#/$defs/File"
      },
      "title": "Files",
      "type": "array"
    },
    "content_id": {
      "pattern": "^[0-9a-f]{64}$",
      "title": "Content Id",
      "type": "string"
    }
  },
  "required": [
    "schema",
    "owner_ref",
    "fy",
    "revision",
    "as_of",
    "known_at",
    "policy_version",
    "report_digest",
    "ownership",
    "residency",
    "coverage",
    "inventory_at",
    "gaps",
    "files",
    "content_id"
  ],
  "title": "Manifest",
  "type": "object"
}
```

### actuals.json schema

```json
{
  "$defs": {
    "Actual": {
      "additionalProperties": false,
      "properties": {
        "logical_id": {
          "format": "uuid",
          "title": "Logical Id",
          "type": "string"
        },
        "id": {
          "format": "uuid",
          "title": "Id",
          "type": "string"
        },
        "version": {
          "minimum": 1,
          "title": "Version",
          "type": "integer"
        },
        "revision": {
          "minimum": 1,
          "title": "Revision",
          "type": "integer"
        },
        "supersedes": {
          "anyOf": [
            {
              "format": "uuid",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Supersedes"
        },
        "account_id": {
          "format": "uuid",
          "title": "Account Id",
          "type": "string"
        },
        "instrument_id": {
          "anyOf": [
            {
              "format": "uuid",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Instrument Id"
        },
        "group": {
          "enum": [
            "fy",
            "prior_context",
            "annual_context",
            "boundary_context",
            "origin_context"
          ],
          "title": "Group",
          "type": "string"
        },
        "kind": {
          "enum": [
            "buy",
            "sell",
            "deposit",
            "withdrawal",
            "fee",
            "opening_cash",
            "opening_units",
            "settlement",
            "fx",
            "dividend",
            "distribution",
            "interest",
            "drp",
            "split",
            "basis_adjustment",
            "classification",
            "transfer",
            "award"
          ],
          "title": "Kind",
          "type": "string"
        },
        "effective_date": {
          "format": "date",
          "title": "Effective Date",
          "type": "string"
        },
        "zone": {
          "pattern": "^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$",
          "title": "Zone",
          "type": "string"
        },
        "executed_at": {
          "anyOf": [
            {
              "format": "date-time",
              "pattern": "Z$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Executed At"
        },
        "offset_seconds": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "title": "Offset Seconds"
        },
        "sequence": {
          "anyOf": [
            {
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "title": "Sequence"
        },
        "settlement_date": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Settlement Date"
        },
        "entitlement": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Entitlement"
        },
        "payment": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Payment"
        },
        "quantity": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Quantity"
        },
        "price": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Price"
        },
        "multiplier": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Multiplier"
        },
        "currency": {
          "anyOf": [
            {
              "enum": [
                "AUD",
                "USD"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Currency"
        },
        "gross": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Gross"
        },
        "fee": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Fee"
        },
        "withheld": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Withheld"
        },
        "franking": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Franking"
        },
        "transaction_fx": {
          "anyOf": [
            {
              "$ref": "#/$defs/Conversion"
            },
            {
              "type": "null"
            }
          ]
        },
        "reporting_fx": {
          "anyOf": [
            {
              "$ref": "#/$defs/Rate"
            },
            {
              "type": "null"
            }
          ]
        },
        "gross_aud": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Gross Aud"
        },
        "aud_reason": {
          "anyOf": [
            {
              "enum": [
                "dated_fx_missing",
                "no_cash_dimension"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Aud Reason"
        },
        "linked_id": {
          "anyOf": [
            {
              "format": "uuid",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Linked Id"
        },
        "split_ratio": {
          "anyOf": [
            {
              "maxItems": 2,
              "minItems": 2,
              "prefixItems": [
                {
                  "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
                  "type": "string"
                },
                {
                  "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
                  "type": "string"
                }
              ],
              "type": "array"
            },
            {
              "type": "null"
            }
          ],
          "title": "Split Ratio"
        },
        "annual": {
          "anyOf": [
            {
              "$ref": "#/$defs/Annual"
            },
            {
              "type": "null"
            }
          ]
        },
        "award": {
          "anyOf": [
            {
              "$ref": "#/$defs/Employee"
            },
            {
              "type": "null"
            }
          ]
        },
        "legs": {
          "items": {
            "$ref": "#/$defs/Leg"
          },
          "minItems": 2,
          "title": "Legs",
          "type": "array"
        },
        "sources": {
          "items": {
            "format": "uuid",
            "type": "string"
          },
          "minItems": 1,
          "title": "Sources",
          "type": "array"
        },
        "current_source": {
          "format": "uuid",
          "title": "Current Source",
          "type": "string"
        },
        "flags": {
          "items": {
            "anyOf": [
              {
                "enum": [
                  "difference",
                  "bridge_missing",
                  "missing_ledger",
                  "missing_control",
                  "cut_unknown",
                  "cut_ambiguous",
                  "basis_mismatch",
                  "conflict",
                  "independence_missing",
                  "evidence_unavailable",
                  "measure_unknown",
                  "pending_unknown",
                  "settled_unknown",
                  "precision_mismatch",
                  "settlement_unknown",
                  "settlement_overdue",
                  "transfer_unmatched"
                ],
                "type": "string"
              },
              {
                "enum": [
                  "selection_missing",
                  "ess_basis_unknown",
                  "opening_basis_unknown",
                  "aud_basis_unknown"
                ],
                "type": "string"
              },
              {
                "enum": [
                  "partial_year",
                  "boundary_uncertain",
                  "dated_fx_missing",
                  "history_unproven",
                  "pending_adjustment",
                  "compensation_value_missing",
                  "quarantine",
                  "owner_excluded",
                  "no_verified_assets",
                  "mirror",
                  "excluded",
                  "unverified",
                  "missing_scope",
                  "missing_coverage",
                  "residency_unknown",
                  "original_not_supplied",
                  "ess_review",
                  "coverage_unproven",
                  "transfer_context_missing",
                  "transfer_dependency",
                  "classification_review",
                  "no_fy_activity",
                  "fx_source_unavailable"
                ],
                "type": "string"
              }
            ]
          },
          "title": "Flags",
          "type": "array"
        }
      },
      "required": [
        "logical_id",
        "id",
        "version",
        "revision",
        "supersedes",
        "account_id",
        "instrument_id",
        "group",
        "kind",
        "effective_date",
        "zone",
        "executed_at",
        "offset_seconds",
        "sequence",
        "settlement_date",
        "entitlement",
        "payment",
        "quantity",
        "price",
        "multiplier",
        "currency",
        "gross",
        "fee",
        "withheld",
        "franking",
        "transaction_fx",
        "reporting_fx",
        "gross_aud",
        "aud_reason",
        "linked_id",
        "split_ratio",
        "annual",
        "award",
        "legs",
        "sources",
        "current_source",
        "flags"
      ],
      "title": "Actual",
      "type": "object"
    },
    "Annual": {
      "additionalProperties": false,
      "properties": {
        "start": {
          "format": "date",
          "title": "Start",
          "type": "string"
        },
        "end": {
          "format": "date",
          "title": "End",
          "type": "string"
        },
        "component": {
          "anyOf": [
            {
              "enum": [
                "return_of_capital",
                "unclassified"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Component"
        },
        "component_ref": {
          "anyOf": [
            {
              "pattern": "^[0-9a-f]{64}$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Component Ref"
        },
        "authority_ref": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Authority Ref",
          "type": "string"
        }
      },
      "required": [
        "start",
        "end",
        "component",
        "component_ref",
        "authority_ref"
      ],
      "title": "Annual",
      "type": "object"
    },
    "Control": {
      "additionalProperties": false,
      "properties": {
        "currency": {
          "enum": [
            "AUD",
            "USD"
          ],
          "title": "Currency",
          "type": "string"
        },
        "settled": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Settled",
          "type": "string"
        },
        "unsettled": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Unsettled",
          "type": "string"
        },
        "income": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Income",
          "type": "string"
        },
        "withheld": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Withheld",
          "type": "string"
        },
        "expenses": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Expenses",
          "type": "string"
        }
      },
      "required": [
        "currency",
        "settled",
        "unsettled",
        "income",
        "withheld",
        "expenses"
      ],
      "title": "Control",
      "type": "object"
    },
    "Conversion": {
      "additionalProperties": false,
      "properties": {
        "received_currency": {
          "enum": [
            "AUD",
            "USD"
          ],
          "title": "Received Currency",
          "type": "string"
        },
        "received": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Received",
          "type": "string"
        },
        "rate": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Rate",
          "type": "string"
        },
        "fee_included": {
          "title": "Fee Included",
          "type": "boolean"
        },
        "spread": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Spread"
        }
      },
      "required": [
        "received_currency",
        "received",
        "rate",
        "fee_included",
        "spread"
      ],
      "title": "Conversion",
      "type": "object"
    },
    "Disposal": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "format": "uuid",
          "title": "Id",
          "type": "string"
        },
        "account_id": {
          "format": "uuid",
          "title": "Account Id",
          "type": "string"
        },
        "instrument_id": {
          "format": "uuid",
          "title": "Instrument Id",
          "type": "string"
        },
        "lot_id": {
          "anyOf": [
            {
              "format": "uuid",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Lot Id"
        },
        "units": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Units",
          "type": "string"
        },
        "currency": {
          "enum": [
            "AUD",
            "USD"
          ],
          "title": "Currency",
          "type": "string"
        },
        "gross": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Gross",
          "type": "string"
        },
        "fee": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Fee",
          "type": "string"
        },
        "proceeds": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Proceeds",
          "type": "string"
        },
        "native_cost": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Native Cost"
        },
        "basis_aud": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Basis Aud"
        },
        "basis_reason": {
          "anyOf": [
            {
              "enum": [
                "selection_missing",
                "ess_basis_unknown",
                "opening_basis_unknown",
                "aud_basis_unknown"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Basis Reason"
        },
        "lineage": {
          "items": {
            "format": "uuid",
            "type": "string"
          },
          "title": "Lineage",
          "type": "array"
        }
      },
      "required": [
        "id",
        "account_id",
        "instrument_id",
        "lot_id",
        "units",
        "currency",
        "gross",
        "fee",
        "proceeds",
        "native_cost",
        "basis_aud",
        "basis_reason",
        "lineage"
      ],
      "title": "Disposal",
      "type": "object"
    },
    "Employee": {
      "additionalProperties": false,
      "properties": {
        "plan_ref": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Plan Ref",
          "type": "string"
        },
        "grant_ref": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Grant Ref",
          "type": "string"
        },
        "tranche_ref": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Tranche Ref",
          "type": "string"
        },
        "action": {
          "enum": [
            "allocation",
            "vest",
            "release",
            "delivery",
            "lapse",
            "withholding",
            "clearance"
          ],
          "title": "Action",
          "type": "string"
        },
        "restriction": {
          "enum": [
            "unknown",
            "restricted",
            "cleared"
          ],
          "title": "Restriction",
          "type": "string"
        },
        "expiry": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Expiry"
        },
        "ess_ref": {
          "anyOf": [
            {
              "pattern": "^[0-9a-f]{64}$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Ess Ref"
        }
      },
      "required": [
        "plan_ref",
        "grant_ref",
        "tranche_ref",
        "action",
        "restriction",
        "expiry",
        "ess_ref"
      ],
      "title": "Employee",
      "type": "object"
    },
    "Leg": {
      "additionalProperties": false,
      "properties": {
        "commodity": {
          "anyOf": [
            {
              "enum": [
                "AUD",
                "USD"
              ],
              "type": "string"
            },
            {
              "format": "uuid",
              "type": "string"
            }
          ],
          "title": "Commodity"
        },
        "compartment": {
          "enum": [
            "units",
            "settled",
            "unsettled",
            "transit",
            "award_memo",
            "award_control",
            "compensation",
            "compensation_value",
            "memo",
            "opening_equity",
            "external_capital",
            "expense",
            "market",
            "transformation",
            "income",
            "withholding",
            "drp_clearing",
            "basis_adjustment",
            "classification",
            "fx_clearing"
          ],
          "title": "Compartment",
          "type": "string"
        },
        "delta": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Delta",
          "type": "string"
        }
      },
      "required": [
        "commodity",
        "compartment",
        "delta"
      ],
      "title": "Leg",
      "type": "object"
    },
    "Parcel": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "format": "uuid",
          "title": "Id",
          "type": "string"
        },
        "account_id": {
          "format": "uuid",
          "title": "Account Id",
          "type": "string"
        },
        "instrument_id": {
          "format": "uuid",
          "title": "Instrument Id",
          "type": "string"
        },
        "acquired": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Acquired"
        },
        "original_units": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Original Units",
          "type": "string"
        },
        "units": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Units"
        },
        "currency": {
          "anyOf": [
            {
              "enum": [
                "AUD",
                "USD"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Currency"
        },
        "consideration": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Consideration"
        },
        "fee": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Fee"
        },
        "native_cost": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Native Cost"
        },
        "basis_aud": {
          "anyOf": [
            {
              "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Basis Aud"
        },
        "basis_reason": {
          "anyOf": [
            {
              "enum": [
                "selection_missing",
                "ess_basis_unknown",
                "opening_basis_unknown",
                "aud_basis_unknown"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Basis Reason"
        },
        "lineage": {
          "items": {
            "format": "uuid",
            "type": "string"
          },
          "title": "Lineage",
          "type": "array"
        },
        "award_id": {
          "anyOf": [
            {
              "format": "uuid",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Award Id"
        },
        "restriction": {
          "anyOf": [
            {
              "enum": [
                "unknown",
                "restricted",
                "cleared"
              ],
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Restriction"
        },
        "clearance": {
          "anyOf": [
            {
              "type": "boolean"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Clearance"
        }
      },
      "required": [
        "id",
        "account_id",
        "instrument_id",
        "acquired",
        "original_units",
        "units",
        "currency",
        "consideration",
        "fee",
        "native_cost",
        "basis_aud",
        "basis_reason",
        "lineage",
        "award_id",
        "restriction",
        "clearance"
      ],
      "title": "Parcel",
      "type": "object"
    },
    "Pool": {
      "additionalProperties": false,
      "properties": {
        "account_id": {
          "format": "uuid",
          "title": "Account Id",
          "type": "string"
        },
        "instrument_id": {
          "format": "uuid",
          "title": "Instrument Id",
          "type": "string"
        },
        "units": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Units",
          "type": "string"
        },
        "lot_ids": {
          "items": {
            "format": "uuid",
            "type": "string"
          },
          "title": "Lot Ids",
          "type": "array"
        },
        "sale_ids": {
          "items": {
            "format": "uuid",
            "type": "string"
          },
          "title": "Sale Ids",
          "type": "array"
        }
      },
      "required": [
        "account_id",
        "instrument_id",
        "units",
        "lot_ids",
        "sale_ids"
      ],
      "title": "Pool",
      "type": "object"
    },
    "Rate": {
      "additionalProperties": false,
      "properties": {
        "aud_per_unit": {
          "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
          "title": "Aud Per Unit",
          "type": "string"
        },
        "effective_at": {
          "format": "date-time",
          "pattern": "Z$",
          "title": "Effective At",
          "type": "string"
        },
        "source_id": {
          "format": "uuid",
          "title": "Source Id",
          "type": "string"
        },
        "digest": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Digest",
          "type": "string"
        },
        "available": {
          "title": "Available",
          "type": "boolean"
        }
      },
      "required": [
        "aud_per_unit",
        "effective_at",
        "source_id",
        "digest",
        "available"
      ],
      "title": "Rate",
      "type": "object"
    },
    "Source": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "format": "uuid",
          "title": "Id",
          "type": "string"
        },
        "account_id": {
          "format": "uuid",
          "title": "Account Id",
          "type": "string"
        },
        "digest": {
          "pattern": "^[0-9a-f]{64}$",
          "title": "Digest",
          "type": "string"
        },
        "original": {
          "anyOf": [
            {
              "pattern": "^[0-9a-f]{64}$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "title": "Original"
        },
        "locator": {
          "pattern": "^(line:[1-9][0-9]*|(page|line):[1-9][0-9]*/item:[1-9][0-9]*)$",
          "title": "Locator",
          "type": "string"
        },
        "available": {
          "title": "Available",
          "type": "boolean"
        },
        "copy_approved": {
          "title": "Copy Approved",
          "type": "boolean"
        }
      },
      "required": [
        "id",
        "account_id",
        "digest",
        "original",
        "locator",
        "available",
        "copy_approved"
      ],
      "title": "Source",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "schema": {
      "const": "desk.evidence/1",
      "title": "Schema",
      "type": "string"
    },
    "owner_ref": {
      "format": "uuid",
      "title": "Owner Ref",
      "type": "string"
    },
    "fy": {
      "pattern": "^[0-9]{4}-[0-9]{2}$",
      "title": "Fy",
      "type": "string"
    },
    "revision": {
      "minimum": 0,
      "title": "Revision",
      "type": "integer"
    },
    "as_of": {
      "format": "date-time",
      "pattern": "Z$",
      "title": "As Of",
      "type": "string"
    },
    "known_at": {
      "format": "date-time",
      "pattern": "Z$",
      "title": "Known At",
      "type": "string"
    },
    "policy_version": {
      "anyOf": [
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Policy Version"
    },
    "report_digest": {
      "pattern": "^[0-9a-f]{64}$",
      "title": "Report Digest",
      "type": "string"
    },
    "accounts": {
      "items": {
        "format": "uuid",
        "type": "string"
      },
      "title": "Accounts",
      "type": "array"
    },
    "instruments": {
      "items": {
        "format": "uuid",
        "type": "string"
      },
      "title": "Instruments",
      "type": "array"
    },
    "events": {
      "items": {
        "$ref": "#/$defs/Actual"
      },
      "title": "Events",
      "type": "array"
    },
    "lots": {
      "items": {
        "$ref": "#/$defs/Parcel"
      },
      "title": "Lots",
      "type": "array"
    },
    "transit": {
      "items": {
        "$ref": "#/$defs/Parcel"
      },
      "title": "Transit",
      "type": "array"
    },
    "sales": {
      "items": {
        "$ref": "#/$defs/Disposal"
      },
      "title": "Sales",
      "type": "array"
    },
    "unresolved": {
      "items": {
        "$ref": "#/$defs/Pool"
      },
      "title": "Unresolved",
      "type": "array"
    },
    "sources": {
      "items": {
        "$ref": "#/$defs/Source"
      },
      "title": "Sources",
      "type": "array"
    },
    "controls": {
      "items": {
        "$ref": "#/$defs/Control"
      },
      "title": "Controls",
      "type": "array"
    },
    "tax_estimate": {
      "title": "Tax Estimate",
      "type": "null"
    }
  },
  "required": [
    "schema",
    "owner_ref",
    "fy",
    "revision",
    "as_of",
    "known_at",
    "policy_version",
    "report_digest",
    "accounts",
    "instruments",
    "events",
    "lots",
    "transit",
    "sales",
    "unresolved",
    "sources",
    "controls",
    "tax_estimate"
  ],
  "title": "Actuals",
  "type": "object"
}
```

## Synthetic examples

One AUD deposit in a partial FY. IDs and source digests are fictitious;
the JSON is expanded for reading. Canonicalise it before comparing hashes.

### manifest.json example

```json
{
  "as_of": "2024-10-01T00:00:00Z",
  "coverage": "unavailable",
  "files": [
    {
      "name": "actuals.json",
      "size": 1799,
      "sha256": "bbbf31f7a9f948cc6e55bb801663aa4ac63b280dc36b11441b66b93ced901f05"
    },
    {
      "name": "review.html",
      "size": 2519,
      "sha256": "197f6b8e8f1daa9bd9ae38b5e4d1c8b31de93e7976bc391e41d781345ee012bf"
    }
  ],
  "fy": "2024-25",
  "gaps": [
    "coverage_unproven",
    "missing_control",
    "no_verified_assets",
    "partial_year",
    "residency_unknown"
  ],
  "inventory_at": "2024-10-01T00:00:00Z",
  "known_at": "2024-10-02T00:00:00Z",
  "owner_ref": "00000000-0000-4000-8000-000000000001",
  "ownership": [
    {
      "award": "unavailable",
      "basis": "unavailable",
      "cash": "incomplete",
      "gaps": [
        "missing_control",
        "no_verified_assets"
      ],
      "history": "incomplete",
      "id": "00000000-0000-4000-8000-000000000002",
      "ownership": "included",
      "quantity": "unavailable"
    }
  ],
  "policy_version": 1,
  "report_digest": "1111111111111111111111111111111111111111111111111111111111111111",
  "residency": "unknown",
  "revision": 3,
  "schema": "desk.evidence/1",
  "content_id": "570dc03366a89808b2ced0e33c4e92363b494635f545177d48fce3cf687cfc2a"
}
```

### actuals.json example

```json
{
  "accounts": [
    "00000000-0000-4000-8000-000000000002"
  ],
  "as_of": "2024-10-01T00:00:00Z",
  "controls": [
    {
      "currency": "AUD",
      "expenses": "0",
      "income": "0",
      "settled": "10.00",
      "unsettled": "0",
      "withheld": "0"
    }
  ],
  "events": [
    {
      "account_id": "00000000-0000-4000-8000-000000000002",
      "annual": null,
      "aud_reason": null,
      "award": null,
      "currency": "AUD",
      "current_source": "00000000-0000-4000-8000-000000000003",
      "effective_date": "2024-08-01",
      "entitlement": null,
      "executed_at": null,
      "fee": null,
      "flags": [],
      "franking": null,
      "gross": "10.00",
      "gross_aud": "10.00",
      "group": "fy",
      "id": "00000000-0000-4000-8000-000000000004",
      "instrument_id": null,
      "kind": "deposit",
      "legs": [
        {
          "commodity": "AUD",
          "compartment": "settled",
          "delta": "10.00"
        },
        {
          "commodity": "AUD",
          "compartment": "external_capital",
          "delta": "-10.00"
        }
      ],
      "linked_id": null,
      "logical_id": "00000000-0000-4000-8000-000000000003",
      "multiplier": null,
      "offset_seconds": null,
      "payment": null,
      "price": null,
      "quantity": null,
      "reporting_fx": null,
      "revision": 3,
      "sequence": null,
      "settlement_date": null,
      "sources": [
        "00000000-0000-4000-8000-000000000003"
      ],
      "split_ratio": null,
      "supersedes": null,
      "transaction_fx": null,
      "version": 1,
      "withheld": null,
      "zone": "Australia/Sydney"
    }
  ],
  "fy": "2024-25",
  "instruments": [],
  "known_at": "2024-10-02T00:00:00Z",
  "lots": [],
  "owner_ref": "00000000-0000-4000-8000-000000000001",
  "policy_version": 1,
  "report_digest": "1111111111111111111111111111111111111111111111111111111111111111",
  "revision": 3,
  "sales": [],
  "schema": "desk.evidence/1",
  "sources": [
    {
      "account_id": "00000000-0000-4000-8000-000000000002",
      "available": true,
      "copy_approved": false,
      "digest": "2222222222222222222222222222222222222222222222222222222222222222",
      "id": "00000000-0000-4000-8000-000000000003",
      "locator": "page:1/item:1",
      "original": "3333333333333333333333333333333333333333333333333333333333333333"
    }
  ],
  "tax_estimate": null,
  "transit": [],
  "unresolved": []
}
```
