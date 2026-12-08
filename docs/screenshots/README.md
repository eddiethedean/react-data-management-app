# Data Mover desktop screenshots

The current React captures use a disposable local demo and a 1440 × 1000 Chromium viewport.
Build and start the demo with `make demo`, then open the sign-in page and capture the Pipelines
workspace in both account color modes. Use the demo credentials printed by the launcher.

- [React sign-in](react-login.jpg)
- [React Pipelines, dark](react-pipelines.jpg)
- [React Pipelines, light](react-pipelines-light.jpg)

The historical capture commands below apply to the [original source revision](https://github.com/eddiethedean/user-token-management-app/tree/f5425dec29be28c2ae862a74a76d49f0e63636ba).


The November 16, 2026 baseline (version `271026.0`) shows the CSIO workspace identity.
Connections, Diagnostics, and Audit log were refreshed December 2, 2026 on build `021226.0`
with partial connection editing, startup consent and approved scratch previews, and error filtering.
These are actual Chromium captures of the Folio UI at desktop widths; full-page JPEGs include
content below the viewport. The [capture manifest](capture-manifest.json) preserves the original
baseline date and viewport and records per-file date, version, viewport, dimensions and SHA-256
overrides for the refreshed six administrator images (1440 × 1000 dark and 1280 × 900 light).
Other dated captures retain their original provenance.

## Gallery

The [token-expiry status capture](token-expiry-status.png) was refreshed November 16, 2026,
version `271026.0`. It shows the full **Status** page with synthetic, user-supplied expiry dates:
MSS on November 21 at 12:00 UTC and MCS-COP on November 15 at 12:00 UTC. At capture time, one
date was within seven days and the other had passed. These are emulated health checks, not live
token validation. The [capture metadata](token-expiry-capture.json) records the image hash,
dimensions, dates, and fixture details.

To reproduce this view, start an isolated demo as described below and use the ordinary MSS and
MCS-COP credential forms to enter synthetic demo bundles with one UTC expiry date within seven
days and one in the past. Then open **Status**. The saved dates in this capture are examples and
will become historical; choose dates relative to your capture day to reproduce the warning states.

| Screen | Dark | Light |
| --- | --- | --- |
| Sign in | [View](login.jpg) | [View](login-light.jpg) |
| Live PostgreSQL → Databricks transfer | [View](pipeline-live.jpg) | [View](pipeline-live-light.jpg) |
| Completed transfer panel | [View](transfer-complete-dark.jpg) | [View](transfer-complete-light.jpg) |
| Route setup and expanded navigation | [View](navigation-expanded.jpg) | [View](navigation-expanded-light.jpg) |
| Target schema preview | [View](schema-preview.jpg) | [View](schema-preview-light.jpg) |
| Saved routes | [View](saved-routes.jpg) | [View](saved-routes-light.jpg) |
| Encrypted connection forms | [View](connection-credentials.jpg) | [View](connection-credentials-light.jpg) |
| Four-provider connection status | [View](connections-status.jpg) | [View](connections-status-light.jpg) |
| Administrator live diagnostics, ready to run | [View](live-diagnostics.jpg) | [View](live-diagnostics-light.jpg) |
| CDO-5047 completed support report preview (December 2, 2026) | [View](diagnostic-support-report-dark.png) | [View](diagnostic-support-report-light.png) |
| CDO-5054 completed CSV-to-PostgreSQL smoke result (December 2, 2026) | [View](diagnostic-smoke-result-dark.png) | [View](diagnostic-smoke-result-light.png) |
| LD-6 route matrix accepted plan | [View](diagnostic-matrix-preview-dark.png) | [View](diagnostic-matrix-preview-light.png) |
| LD-6 route matrix verified seed and append | [View](diagnostic-matrix-checks-dark.png) | [View](diagnostic-matrix-checks-light.png) |
| LD-6 route matrix completed report | [View](diagnostic-matrix-result-dark.png) | [View](diagnostic-matrix-result-light.png) |
| Account | [View](account.jpg) | [View](account-light.jpg) |
| Team | [View](team.jpg) | [View](team-light.jpg) |
| Successful-transfer audit events | [View](audit-activity.jpg) | [View](audit-activity-light.jpg) |

The live monitor shows a successful three-row PostgreSQL source replacing the synthetic Delta table
`demo.analytics.readiness_events`. The schema comparison reports all four columns matching. The
connection screen includes MSS, MCS-COP, PostgreSQL, and Databricks. Account and Team contain only
the synthetic documentation administrator. The current Connections forms show saved-value masks,
partial edits and the saved Databricks startup policy. Diagnostics has distinct readiness and
approved scratch preview controls; Audit log shows successful pipeline completion and the
**Errors only** filter.

See the [guardrail gallery](stories/README.md) for all eleven focused story captures, findings,
Hash/Remove choices, blocked and failed outcomes, transformed schemas, and audit evidence.

The [CDO-5047 report captures](diagnostic-support-report-capture.json) have separate metadata:
they show the completed synthetic report panel in version `011226.1` at 1440px dark and 1280px
light desktop widths. No provider systems were contacted.

The [CDO-5054 smoke captures](diagnostic-smoke-capture.json) show the
[accepted preview](diagnostic-smoke-preview-dark.png) and result panel in version
`021226.0`: six synthetic rows expected and observed, exact readback verified and
automatic cleanup removed. These are loopback demo captures, not NIPR evidence.

## Transfer animation

The recordings show the actual demo lifecycle through loading to success in each mode. Frame
intervals come from capture timestamps. The native stage percentage is not a measurement of bytes
transferred. Packet motion runs only during loading and settles to a static success check.
The manifest lists the observed states; no state, progress value, UI style, or connector delay is
injected. GIF playback itself does not inherit the browser's reduced-motion preference; use the
static completed panels above when motion is undesirable.

![Dark transfer lifecycle from PostgreSQL to a Databricks Delta table](transfer-lifecycle-dark.gif)

![Light transfer lifecycle from PostgreSQL to a Databricks Delta table](transfer-lifecycle-light.gif)

## Fixture and scope

- A separate SQLite database, synthetic documentation account, fake encrypted credentials, and
  loopback server are used. Remote systems are never contacted. Use only a disposable local demo.
- The capture script refuses non-loopback targets and checks the simulated-environment footer.
  It saves a replace route, executes it, checks success and row counts, then captures both modes.
- Theme changes use the normal preferences action. Tabs use their ordinary controls. DOM content,
  CSS, and provider responses are not changed for screenshots.
- Captures check page-level horizontal overflow, browser exceptions, four-provider presence,
  and terminal run success. A human visual inspection remains necessary.
- These screenshots demonstrate the offline UI, not live PAT acceptance, compute startup,
  Unity Catalog permissions, or Delta publication guarantees. See the
  [Databricks operator guide](../providers/databricks.md).
- Mobile is outside this desktop capture scope. Release notes, archived plans, and dated QA
  artifacts retain their original evidence.

## Reproduce

### Refreshed administrator views

The current captures come from the locked desktop regression with an isolated seeded demo and
synthetic scratch approval. It captures Connections before any credentials are entered, Diagnostics
before any check starts, and Audit log after a successful synthetic pipeline transfer.

```sh
CAPTURE_DIR=$(mktemp -d)
uv run --locked --extra dev pytest tests/e2e/test_desktop_browser.py \
  -m desktop_browser -k desktop_connection_diagnostics_and_transfer --basetemp "$CAPTURE_DIR"
```

The six named Connections, Diagnostics and Audit JPEGs are written in the test's temporary
directory. Review the images before replacing the corresponding gallery files; update each
replacement's manifest hash, capture date, build version and viewport/dimensions without
relabeling other historical captures. The disposable test server is stopped automatically.

### Full baseline gallery

Prerequisites: the repository virtualenv, Node.js, Playwright with Chromium, and optionally a Python
interpreter with Pillow for GIF encoding. Install Playwright/Pillow in your preferred tooling
environment; they are documentation tools, not application runtime requirements. Set `NODE_PATH`
when Playwright is provided by an external runtime.

From the repository root, create a fresh temporary directory and start the demo in one terminal:

```sh
DOCS_DEMO_DIR=$(mktemp -d)
export DOCS_PASSWORD="$(.venv/bin/python -m app.local_secrets demo-password)"
# Use only the seeded demo endpoint; never substitute a real connection.
export DIAGNOSTIC_SCRATCH_APPROVALS="$(uv run --locked --extra dev python - <<'PYCODE'
import json
from app.services.demo import DEMO_CONNECTION_CREDENTIALS
from app.services.diagnostic_scratch import endpoint_fingerprint

print(json.dumps([{
    "approval_id": "demo-postgres-scratch",
    "provider": "postgres",
    "endpoint_fingerprint": endpoint_fingerprint("postgres", DEMO_CONNECTION_CREDENTIALS["postgres"]),
    "namespace": {"schema": "staging"},
    "write_modes": ["create"],
    "cleanup": "automatic",
}]))
PYCODE
)"
DEMO_DATABASE_URL="sqlite:///${DOCS_DEMO_DIR}/docs.db" \
  DEMO_PORT=8878 \
  DEMO_ADMIN_EMAIL=docs@example.gov \
  make demo
```

Use a free port. This leaves the usual `data-mover-demo.db` untouched. Stop the server after
capture and remove the temporary directory when finished.

In a second terminal:

```sh
export DOCS_BASE_URL=http://127.0.0.1:8878
export DOCS_PASSWORD="$(.venv/bin/python -m app.local_secrets demo-password)"
node scripts/capture_docs_screenshots.cjs
```

To regenerate the lifecycle GIFs as well, select a Python executable with Pillow:

```sh
export DOCS_BASE_URL=http://127.0.0.1:8878
export DOCS_PASSWORD="$(.venv/bin/python -m app.local_secrets demo-password)"
DOCS_ANIMATION_PYTHON=/path/to/python-with-pillow \
  node scripts/capture_docs_screenshots.cjs
```

Set `DOCS_PASSWORD` in both terminals to the private local demo password created by the helper
above. `DOCS_BASE_URL` and `DOCS_EMAIL` can point the script at a differently configured isolated
demo. The screenshot commands above set the local base URL to `http://127.0.0.1:8878`.
Use a fresh database per complete capture so saved routes and audit records stay uncluttered.
The script requires the synthetic approved destination to be visible before refreshing the gallery.
It stages 24 JPEGs and validates hashes before publishing them; GIF-enabled runs also capture two
animations and record their frame counts and observed states. Without the animation option,
existing GIFs and their original provenance are retained in the merged manifest. Temporary
capture files are removed automatically. Use `DOCS_OUTPUT_DIR=/path/to/temporary/gallery` to review
an isolated candidate capture instead of writing to the repository's gallery.
If loading was missed between polls, the animation capture fails rather than labeling a still image
as a transfer recording; rerun it.

Refresh the guardrail panels with their separate [fixture instructions](stories/README.md#reproduce).
Inspect the images and compare captions against visible UI, then run:

```sh
make docs-check
node --check scripts/capture_docs_screenshots.cjs
node --test scripts/capture_docs_screenshots.test.cjs
node --check scripts/capture_guardrail_screenshots.cjs
git diff --check
```

The [LD-6 matrix captures](diagnostic-matrix-capture.json) use the current working-tree
implementation on December 2, 2026, app build `021226.1` and schema `0033_diag_matrix_plan`.
The selected append case independently verifies a two-row seed and eight-row destination;
MSS is visibly blocked without a scratch approval. These synthetic captures are not NIPR evidence.
