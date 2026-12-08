# Guardrail story screenshot evidence

> **Historical UI captures.** These images document the Hedron/HTMX interface captured on November
> 16, 2026 (application version `271026.0`). The main app has since moved to React; the captures
> remain evidence of the synthetic scenarios and UI at that time, not current UI screenshots.

The [current React screenshot gallery](../README.md) shows the present desktop interface. The
[React migration record](../../plans/react-frontend-migration.md) and
[desktop browser suite](../../../tests/e2e/test_desktop_browser.py) document current implementation
and interaction coverage. The manifest below preserves the original capture time, visible panel
text, selected controls, viewport, and image SHA-256 hashes.

## Fixture and scope

- A fresh temporary SQLite database and `docs@example.gov` administrator are
  created for each server session. The fixture does not reuse the user's demo
  database or saved pipelines; stopping the server removes the temporary database.
- All provider connections use the built-in local emulators. On
  `mission_orders.parquet`, the Foundry emulator supplies `pii` on `unit_name`
  and `sensitive` on `score`. On `readiness_rollup.parquet`, it supplies a
  table-level `restricted` marker. Both initial inspection and marking refresh
  return the markers, so cached schema refresh does not invalidate the example.
- `guardrail-story-fixture.csv` has 1,002 rows and columns `id`, `ssn`, and
  `alternate`. The first 1,000 rows have no SSN matches. The final two rows
  produce two matches in `ssn` and one in `alternate`. Values are synthetic and
  do not appear in screenshots. The batch-row ceiling is 1,000.
- Content choices are `ssn: Hash` and `alternate: Remove`. The same uploaded
  source is run first without decisions (blocked), then with saved decisions
  (succeeded). A separate route to `guardrail_failed` deliberately raises a
  synthetic preparation error to demonstrate the retained `selected` outcome.
- Successful, blocked, and failed run images show actual persisted worker
  results. The source/destination manifest image shows the original three
  source columns and the two committed destination columns. It does not display
  source row values or HMAC digests.
- The audit summary is captured with **View details** collapsed. The complete
  safe synthetic payload is exported to [audit-example.json](audit-example.json).
  The live UI horizontally scrolls long payloads when expanded; the image does
  not claim to show the full payload or detailed guardrail findings.

The screenshots demonstrate UI behavior with local emulators. The
[acceptance audit](../../plans/open-guardrail-issue-acceptance.md) separately maps
live-reader HTTP contracts, full-scan-before-write ordering, actual transformed
batch contents, and PostgreSQL transaction tests. Screenshots alone do not prove
these implementation contracts or a live Foundry deployment.

## Image index

| Image | Exact UI state | Look at |
| --- | --- | --- |
| [CDO-4552 metadata findings](CDO-4552-metadata-findings.jpg) | Pre-run; no choices saved yet | Foundry metadata, `score` / `unit_name`, Flagged, Choose an action |
| [CDO-4556 table warning](CDO-4556-table-block.jpg) | Pre-run table-level block | Table-level sensitivity, blocked action text, disabled scan button |
| [CDO-4556 blocked run](CDO-4556-blocked-run.jpg) | Persisted worker table block | Blocked before writes, 0 scanned rows, execution not started, destination unchanged |
| [CDO-4559 metadata actions](CDO-4559-metadata-actions.jpg) | Saved choices; no transfer yet | `score`: Remove; `unit_name`: Hash |
| [CDO-4563 content scan](CDO-4563-content-scan.jpg) | Preview scan complete; choices unresolved | SSN scan complete, `alternate`: 1 rows; `ssn`: 2 rows |
| [CDO-4567 content actions](CDO-4567-content-actions.jpg) | Saved choices retained after repeat preview scan | `alternate`: Remove; `ssn`: Hash |
| [CDO-4567 unresolved run](CDO-4567-unresolved-run.jpg) | Persisted content block after full extraction/scan | 1,002 scanned rows, No Action, review_required, destination unchanged |
| [CDO-4571 applied actions](CDO-4571-transformed-run.jpg) | Successful committed transfer | Actions applied, execution completed, both outcomes applied |
| [CDO-4571 destination schema](CDO-4571-destination-schema.jpg) | Expanded persisted manifests from the successful run | Source has 3 columns; destination has 2 and omits `alternate` |
| [CDO-4575 failed preparation](CDO-4575-failed-run.jpg) | Scan complete; preparation failed | Action selected; transfer failed, both outcomes selected, destination unchanged |
| [CDO-4575 audit summary](CDO-4575-run-audit.jpg) | Filtered audit event with details collapsed | pipeline.run.completed, success badge, View details control |

## Current verification

The historical capture generator and its old Hedron build dependencies have been removed. Use
`make browser-check` to exercise the current React desktop workflows against an isolated synthetic
demo server. That suite validates current interactions but does not regenerate these historical
images. The old images should be regenerated only from a matching pre-cutover source revision.
