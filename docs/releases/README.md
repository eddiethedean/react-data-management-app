# Release notes

This index separates product history from release drafts and platform review notes. Product version
history is maintained in [CHANGELOG.md](../../CHANGELOG.md); entries below describe repository
milestones rather than asserting external publication.
Published status requires separate tag/package and release-approval evidence.

| Release note | Status | Scope |
|---|---|---|
| [Unreleased changes](../../CHANGELOG.md#unreleased) | Current working-tree additions | Credential-generation guards, timestamp/numeric/CSV integrity, recovery retention, queue wakeups, token expiry, and the four-provider desktop demo |
| [Data Mover 021226.2](../../CHANGELOG.md#0212262--2026-12-02) | Current repository release | LD-6 (CDO-5058) approved route and write-mode matrix, verified synthetic fixtures and cleanup evidence, explicit case selection, and improved desktop feedback. NIPR acceptance pending. |
| [Data Mover 021226.1](../../CHANGELOG.md#0212261--2026-12-02) | Historical repository release | LD-5 (CDO-5054) approved CSV-to-PostgreSQL smoke transfer with bounded readback, independent cleanup and fenced recovery; diagnostic child authorization migration; documentation and screenshot tooling. NIPR acceptance pending. |
| [Data Mover 021226.0](../../CHANGELOG.md#0212260--2026-12-02) | Historical repository release | LD-4 (CDO-5047) sanitized diagnostic support reports and evidence accuracy |
| [Data Mover 011226.1](../../CHANGELOG.md#0112261--2026-12-01) | Historical repository release | Partial connection editing and expanded test quality gates |
| [Data Mover 011226.0](../../CHANGELOG.md#0112260--2026-12-01) | Historical repository release | Version bump |
| [Data Mover 301126.0](../../CHANGELOG.md#3011260--2026-11-30) | Historical repository release | Version bump |
| [Data Mover 171127.1](../../CHANGELOG.md#1711271--2026-11-17) | Historical repository release | Version bump |
| [Data Mover 171126.0](../../CHANGELOG.md#1711260--2026-11-17) | Historical repository release | Version bump |
| [Data Mover 271026.0](../../CHANGELOG.md#2710260--2026-10-27) | Historical repository release | Version bump |
| [Data Mover 221026.0](../../CHANGELOG.md#2210260--2026-10-22) | Historical repository release | Version bump |
| [Data Mover 211026.1](../../CHANGELOG.md#2110261--2026-10-21) | Historical repository release | Version bump |
| [Data Mover 211026.0](../../CHANGELOG.md#2110260--2026-10-21) | Historical repository release | Version bump |
| [Data Mover 102126.0](../../CHANGELOG.md#1021260--2026-10-21) | Historical repository release | Version bump |
| [Data Mover 071026.0](../../CHANGELOG.md#0710260--2026-10-07) | Historical repository release | Version bump |
| [Data Mover 240926.1](../../CHANGELOG.md#2409261--2026-09-24) | Historical repository release | Desktop workspace, pipeline, connection, account, and administration visual refinements |
| [Data Mover 240926.0](../../CHANGELOG.md#2409260--2026-09-24) | Historical repository release | Pipeline readiness and metric provenance, saved-route and catalog reliability, sign-in recovery, and logging configuration |
| [Data Mover 230926.2](../../CHANGELOG.md#2309262--2026-09-23) | Historical repository release | Version bump |
| [Data Mover 230926.1](../../CHANGELOG.md#2309261--2026-09-23) | Historical repository release | Version bump and parallel CI tests with pytest-xdist |
| [Data Mover 230926.0](../../CHANGELOG.md#2309260--2026-09-23) | Historical repository release | Session refresh hardening and user-attributed audit and pipeline run diagnostics |
| [Data Mover 220926.0](../../CHANGELOG.md#2209260--2026-09-22) | Historical repository release | Desktop feedback improvements for sign-in, administration, and pipeline runs |
| [Data Mover 180926.3](../../CHANGELOG.md#1809263--2026-09-18) | Historical repository release | Folio-native desktop visual refinement and production banner verification |
| [Data Mover 180926.1](../../CHANGELOG.md#1809261--2026-09-18) | Historical repository release | Connect styling cache-busting release following the Folio desktop visual refresh |
| [Data Mover 180926.0](../../CHANGELOG.md#1809260--2026-09-18) | Historical repository release | Folio desktop visual refresh, updated documentation screenshots, and consistent dark-mode defaults |
| [Data Mover 170926.1](../../CHANGELOG.md#1709261--2026-09-17) | Historical repository release | Invitation email CC support and older rsconnect deployment compatibility |
| [Data Mover 170926.0](../../CHANGELOG.md#1709260--2026-09-17) | Historical repository release | PostgreSQL repeatable-read extraction, complete configuration reference, and deployment fixes |
| [Data Mover 160926.0](../../CHANGELOG.md#1609260--2026-09-16) | Historical repository release | SOLID connector boundaries, explicit application policies, and decomposed pipeline interactions |
| [Data Mover 150926.0](../../CHANGELOG.md#1509260--2026-09-15) | Historical repository release | Flexible capability-driven pipelines, repeatable demos, and aligned controls |
| [Data Mover 140926.1](../../CHANGELOG.md#1409261--2026-09-14) | Historical repository release | Pipeline workflow and login interaction fixes |
| [Data Mover 140926.0](../../CHANGELOG.md#1409260--2026-09-14) | Historical repository release | Desktop workspace and connection setup redesign |
| [Data Mover 0.1.0](data-mover-0.1.0.md) | Historical repository baseline | First packaged app and security foundations |
| [Data Mover Hedron 0.60 repository note](data-mover-hedron-0.60.md) | Historical / superseded by the Hedron 1.0 train | UI/runtime upgrade and pipeline UX at the 0.60 snapshot |
| [HTMX Framework 0.16.0](hedron-0.16.0.md) | Draft / external PyPI gate | Extras, composition UI, workbenches |
| [ETL Pipeline Framework Beta review](etl-beta-review.md) | Ongoing review template | Streaming, SQL/PySpark, compatibility |

The roadmap-to-artifact map is in [docs/plans](../plans/README.md). Do not mark a draft as published
until the tag, package install, and approval evidence are attached.
