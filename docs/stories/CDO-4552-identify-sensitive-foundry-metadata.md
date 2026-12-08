# Story CDO-4552: Identify sensitive Foundry metadata

[Jira CDO-4552](https://idstjira.socom.mil/jira/browse/CDO-4552) · [Epic CDO-4551: Sensitive Data Guardrails](CDO-4551-sensitive-data-guardrails-epic.md) · [Issue export](../../artifacts/jira/data-mover-sensitive-data-guardrails-issues.csv)

Reviewed against the current implementation on October 6, 2026.

## User story

As a pipeline owner, I want Data Mover to identify sensitivity tags in Foundry metadata so I can review sensitive tables and columns before transfer.

## What the story delivers

When Data Mover inspects a Foundry source, it checks its resource and column metadata for configured sensitivity markers. A finding says whether the marker applies to the table or to a column, names the affected object, and identifies Foundry metadata as the detection source. The review uses schema and marker names only; it does not display source cell values.

The default configured markers are sensitive, pii, phi, ssn, cui, confidential, and restricted. Operators can configure the list. Matching normalizes case and punctuation, and only configured marker names are returned from the connector.

## Implementation

The Foundry connector reads dataset resource markings and schema column markings alongside schema inspection. It follows every resource-marking page before reporting a result and returns table-level and column-level markers in the source schema object. The catalog layer refreshes live markings when it reuses a cached schema, clears any old example values, and preserves the original cache expiry. The pre-run review combines markers from both the schema and the column marker map so the same finding is not duplicated.

Sensitivity metadata is fail-closed: the dataset `getSchema` response must include a schema and a list of named fields. The resource-markings response may omit `data` when there are no markings; when present, it must contain string marking IDs and valid pagination. Every non-direct marking ID must resolve to a non-empty marking name. A missing schema, malformed response, inaccessible resource-marking list, or unresolved marking name is an unavailable-source error. Data Mover does not treat an unknown result as a verified source with no markers. Configure a token with access to both the dataset schema and its resource markings before running a Foundry transfer.

The pagination regression covers an empty first page followed by multiple pages, with a configured PII marking on a later page and a marking ID repeated across pages. The result must include PII, and each unique marking ID is resolved once. A worker integration test confirms later-page PII persists a blocked run before extraction, destination preparation, or writes. Repeated cursors, page-limit exhaustion, malformed pages, and failures after a valid page must fail closed.

The review labels each finding “Foundry metadata” and shows the affected table or column. A table-level finding is presented as a block; a column finding receives a Hash/Remove control in the related [action story](CDO-4559-choose-actions-for-metadata-tagged-columns.md).

## Example

For the synthetic `mission_orders.parquet` source, the emulator supplies a configured `pii` marker on `unit_name` and a `sensitive` marker on `score`. The review shows:

| Detection source | Affected column | Finding |
| --- | --- | --- |
| Foundry metadata | score | Flagged |
| Foundry metadata | unit_name | Flagged |

The row does not include the value held in unit_name. A marker on the dataset itself instead appears as a table-level finding and blocks the source.

## Screenshot

Open **Route setup → Target schema & creator → Sensitive-data guardrails**. This is the panel before any transfer or action selection.

![Focused metadata review showing score and unit_name flagged, with unresolved action selectors](../screenshots/stories/CDO-4552-metadata-findings.jpg)

1. The left **Detection source** cells identify **Foundry metadata**.
2. The middle cells name `score` and `unit_name` and show **Flagged**; no cell values appear.
3. The right **Choose an action** selectors lead to the [metadata action story](CDO-4559-choose-actions-for-metadata-tagged-columns.md). **SSN scan not run** refers to the optional content scan, not the metadata inspection.

The local emulator supplies markers through schema inspection and live marking refresh, so cached schema reuse does not erase the example. This image demonstrates the UI; the live Foundry HTTP reader, pagination, and fail-closed behavior are covered by the [acceptance audit](../plans/open-guardrail-issue-acceptance.md#evidence-references). See [capture provenance](../screenshots/stories/README.md).

## Acceptance criteria and implementation

- Configured Foundry markers are normalized and matched in [guardrails.py](../../app/domain/pipelines/guardrails.py) and [foundry.py](../../app/connectors/foundry.py).
- Table and column markers are carried by the source schema and rendered separately in [pipeline.py](https://github.com/eddiethedean/user-token-management-app/blob/f5425dec29be28c2ae862a74a76d49f0e63636ba/app/ui/routes/pipeline.py).
- Findings expose marker source and affected name, not cell values. Catalog schema cache examples are cleared in [catalogs.py](../../app/services/catalogs.py).
- The Foundry reader rejects unavailable or malformed sensitivity responses and follows resource-marking pagination in [foundry.py](../../app/connectors/foundry.py).

## Related implementation

[Foundry connector](../../app/connectors/foundry.py) · [Catalog service](../../app/services/catalogs.py) · [Guardrail domain](../../app/domain/pipelines/guardrails.py) · [Pre-run review](https://github.com/eddiethedean/user-token-management-app/blob/f5425dec29be28c2ae862a74a76d49f0e63636ba/app/ui/routes/pipeline.py)


## Related Jira tasks

- [CDO task CDO-4553: Data Mover: Map Foundry sensitivity metadata](https://idstjira.socom.mil/jira/browse/CDO-4553)
- [CDO task CDO-4554: Data Mover: Read sensitivity markers from Foundry](https://idstjira.socom.mil/jira/browse/CDO-4554)
- [CDO task CDO-4555: Data Mover: Show Foundry metadata findings in pipeline review](https://idstjira.socom.mil/jira/browse/CDO-4555)
