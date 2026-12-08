# Planned artifacts

This directory contains planning records, delivery evidence, and historical framework artifacts.
The main Data Mover browser UI is React over FastAPI; HED-prefixed plans and HTMX examples below
describe the retired renderer and are not current implementation guidance. Each artifact names its
owner, evidence, and any work that still depends on an external package, publisher account, provider,
or deployment environment.

## Artifact map

The [major SOLID refactor plan](solid-refactor.md) defines application/domain boundaries, an ordered
implementation backlog, transaction and compatibility rules, and acceptance evidence. The first and
second milestone changes are implemented. The [full-refactor remediation](solid-full-refactor-review-remediation.md)
and [drain-failure remediation](solid-runtime-drain-failure-remediation.md) preserve the final
runtime and failed-startup acceptance evidence.
The [caller cancellation bookkeeping plan](solid-runtime-cancellation-bookkeeping-remediation.md)
preserves B1 implementation evidence.
The [AnyIO cancellation propagation plan](solid-runtime-anyio-cancellation-remediation.md) preserves
the preceding implementation evidence.
The [thread/session plan](solid-runtime-thread-session-authority-remediation.md) and
[worker/publication plan](solid-runtime-worker-publication-remediation.md) preserve earlier evidence.
The [user feedback and troubleshooting upgrade plan](user-feedback-observability-upgrade.md)
defines the shared UI outcome, structured diagnostic, redaction, rollout, and acceptance contracts
for sign-in, connection setup, and pipeline execution.
The [feedback matrix](user-feedback-matrix.md) and [diagnostic event dictionary](../diagnostics-event-dictionary.md)
record the released code-to-copy-to-log and operator lookup contracts.

| Plan items | Artifact | State |
|---|---|---|
| React browser UI | [Migration and parity record](react-frontend-migration.md) | Cutover and desktop parity completed; React/FastAPI is the current product interface |
| Administrator promotion | [Epic](../stories/administrator-promotion-epic.md), [story](../stories/administrator-promotion-promote-existing-user.md), [implementation and acceptance evidence](administrator-promotion.md), and [issue CSV](../../artifacts/jira/data-mover-administrator-promotion-issues.csv) | Implemented and verified locally on PostgreSQL, SQLite, and Chromium |
| Pipeline scheduling | [Research and proposed design](pipeline-scheduling-research.md), [epic and nine stories](../stories/pipeline-scheduling-epic.md), and [issue CSV](../../artifacts/jira/data-mover-pipeline-scheduling-issues.csv) | Proposed October 22, 2026; PostgreSQL-backed dispatch with APScheduler 3.x recurrence calculations; implementation and sizing pending |
| HED-1 | [HTMX Framework 0.16 release pack](hedron-0.16-release-pack.md) | Historical external framework release checklist |
| HED-2 | [ADE migration one-pager](ade-migration-one-pager.md) and [learning path](ade-learning-path.md) | Ready for internal review |
| HED-3 | [Data Mover shell patterns](data-mover-shell-patterns.md) | Historical HTMX implementation notes; superseded by the React migration |
| HED-4 | [No-Node workshop](ade-no-node-workshop.md) and [runnable example](../../examples/no_node_data_app/README.md) | Runnable locally |
| HED-5 | [0.17 discovery backlog](hedron-0.17-backlog.md) | Scoped; no dates committed |
| ETL-1 | [ETL integration note](etl-integration-note.md) | Contract defined; framework dependency remains a decision |
| ETL-2 | [SQL/PySpark capability matrix](etl-capability-matrix.md) | Current gaps recorded |
| ETL-3 | [Secret-reference contract](secret-reference-contract.md), schema, and fixtures | Machine-readable and scan-tested |
| ETL-4 | [ETL release tracker](etl-release-tracker.md) | Ongoing review template |
| DM-1–DM-3 | [Access Registry evidence pack](access-registry-evidence.md) | Existing flows and test evidence indexed |
| DM-4 | [Demo checklist](demo-checklist.md) | Scripted happy path and recovery path |
| DM-5–DM-7 | [Pipeline delivery record](pipeline-delivery-record.md) | Implemented scope and follow-up gaps recorded |
| SOLID | [Major SOLID refactor plan](solid-refactor.md) | Milestones and runtime remediations implemented; migration remains |
| SOLID review | [Milestone two remediation plan](solid-milestone-two-remediation.md) | Superseded scope record |
| SOLID follow-up | [Follow-up review fix plan](solid-remediation-follow-up.md) | Superseded scope record |
| SOLID completion | [Remediation completion plan](solid-remediation-completion.md) | Earlier scope implemented; runtime acceptance reopened |
| SOLID six issues | [Six-issue remediation plan](solid-six-issue-remediation.md) | Implemented; S1–S6 acceptance closed |
| SOLID runtime review | [Runtime/lifecycle remediation plan](solid-runtime-lifecycle-remediation.md) | Earlier fixes implemented; runtime acceptance reopened |
| SOLID runtime failures | [Failure handling and legacy ownership plan](solid-runtime-failure-remediation.md) | Earlier fixes implemented; runtime acceptance reopened |
| SOLID owner/outcome review | [Owner generations and shutdown outcomes plan](solid-runtime-owner-outcome-remediation.md) | Earlier fixes implemented; historical evidence |
| SOLID drain/publication review | [Drain completion and owner publication plan](solid-runtime-drain-publication-remediation.md) | Earlier changes implemented; historical evidence |
| SOLID completion/isolation review | [Completion and generation isolation plan](solid-runtime-completion-isolation-remediation.md) | Earlier changes implemented; later R1–R7 remediation closed |
| SOLID retained work review | [Retained work and explicit ownership plan](solid-runtime-retained-work-remediation.md) | Earlier changes implemented; later R1–R7 remediation closed |
| SOLID admission/cancellation review | [Admission, cancellation, and validated publication plan](solid-runtime-admission-cancellation-remediation.md) | Earlier changes implemented; W1–W5 follow-on remediation closed |
| SOLID worker/publication review | [Worker completion, publication, and captured scheduling plan](solid-runtime-worker-publication-remediation.md) | Implemented; W1–W5 acceptance closed |
| SOLID thread/session review | [Thread completion and session authority plan](solid-runtime-thread-session-authority-remediation.md) | Implemented; T1/T2 acceptance closed |
| SOLID AnyIO cancellation review | [AnyIO cancellation propagation plan](solid-runtime-anyio-cancellation-remediation.md) | Implemented; A1 acceptance closed |
| SOLID cancellation bookkeeping review | [Caller cancellation bookkeeping plan](solid-runtime-cancellation-bookkeeping-remediation.md) | Implemented; B1 closed, subsequent full-review findings open |
| SOLID full-refactor review | [Isolation and lifecycle remediation plan](solid-full-refactor-review-remediation.md) | Implemented; FR1–FR5 acceptance closed |
| SOLID drain-failure review | [Drain failures, cancellation origin, and failed startup plan](solid-runtime-drain-failure-remediation.md) | Implemented; D1–D3 acceptance closed |
| Feedback and diagnostics | [User feedback and troubleshooting upgrade plan](user-feedback-observability-upgrade.md) | Implemented locally; deployment/provider gates remain external |
| Live deployment diagnostics | [Implementation plan](live-deployment-diagnostics.md), [epic CDO-5030](../stories/live-deployment-diagnostics-epic.md), [LD-5 CDO-5054](../stories/live-deployment-diagnostics-postgresql-smoke-transfer.md) | LD-1–LD-5 implemented locally; broader routes, integrity matrix, release acceptance and NIPR operator evidence remain pending |
| Pipeline remediation | [Remediation tab implementation plan](pipeline-remediation-tab.md), [epic and six stories](../stories/pipeline-remediation-epic.md), and [41 estimated tasks](../stories/pipeline-remediation-tasks.md) | Proposed; 312 task hours plus a separate 78-hour reserve; guided fixes, readiness, destination review, and linked attempts |
| Sensitive-data guardrails | [Open GitHub issue acceptance audit](open-guardrail-issue-acceptance.md) | All 28 open acceptance records implemented; automated evidence indexed |
| Databricks connector epic | [Implementation plan](databricks-epic-implementation.md), [acceptance ledger](databricks-acceptance.md), [epic](../stories/databricks-connection-epic.md), and [57 implementation tasks](../stories/databricks-connection-tasks.md) | Local connector, durable startup/publication records, UI, and user/operator guides implemented; provider and compute controls default to enabled, transfers require explicit metadata verification; live provider contract, acceptance evidence, annotated screenshots, and release sign-off remain open |

## Review convention

- **Implemented** means the behavior exists in this repository and has named automated evidence.
- **Artifact ready** means the document, fixture, or example is ready for review; it does not claim
  that an external package was published or that a production deployment was approved.
- **External gate** means a maintainer, provider, publisher account, or deployment owner must perform
  the action. No artifact contains a real credential or token.

The source roadmap is preserved as the planning authority; these artifacts are the execution record
and should be linked from release issues and sprint notes.
