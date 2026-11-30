"""Shared HTMX fragment region allowlists."""

from __future__ import annotations

from hedron import FragmentRegion

MAIN_PANEL = FragmentRegion(
    id="main-panel",
    selector="#main-panel",
    description="Authenticated main content panel",
)
PIPELINE_WORKFLOW_STATUS = FragmentRegion(
    id="pipeline-workflow-status",
    selector="#pipeline-workflow-status",
    description="Current pipeline workflow progress",
)
TOAST_HOST = FragmentRegion(
    id="hedron-toast",
    selector="#hedron-toast",
    description="Transient toast notifications",
)
REQUEST_FEEDBACK = FragmentRegion(
    id="request-feedback",
    selector="#request-feedback",
    description="Persistent page-level request feedback",
)
SIDE_NAV = FragmentRegion(
    id="side-nav",
    selector="#side-nav",
    description="Account side navigation",
)
DIAGNOSTIC_RUN = FragmentRegion(
    id="diagnostic-run",
    selector="#diagnostic-run",
    description="Live connection diagnostic overview",
)
DIAGNOSTIC_HISTORY = FragmentRegion(
    id="diagnostic-history",
    selector="#diagnostic-history",
    description="Recent live connection diagnostic runs",
)
DIAGNOSTIC_CHECKS = FragmentRegion(
    id="diagnostic-checks",
    selector="#diagnostic-checks",
    description="Live connection diagnostic check results",
)
DIAGNOSTIC_RESOURCES = FragmentRegion(
    id="diagnostic-resources",
    selector="#diagnostic-resources",
    description="Diagnostic destination holds and cleanup review",
)
DIAGNOSTIC_CONTROL = FragmentRegion(
    id="diagnostic-run-control",
    selector="#diagnostic-run-control",
    description="Start or running state of live connection diagnostics",
)
DIAGNOSTIC_ANNOUNCEMENT = FragmentRegion(
    id="diagnostic-announcement",
    selector="#diagnostic-announcement",
    description="Live status announcements for diagnostic runs",
)
DIALOG_HOST = FragmentRegion(
    id="dialog-host",
    selector="#dialog-host",
    description="Modal dialog host",
)
ACCOUNT_SUMMARY = FragmentRegion(
    id="account-summary",
    selector="#account-summary",
    description="Header account summary",
)
PROFILE_IDENTITY = FragmentRegion(
    id="profile-identity",
    selector="#profile-identity",
    description="Profile identity sidebar",
)
PROFILE_FORM = FragmentRegion(
    id="profile-form-region",
    selector="#profile-form-region",
    description="Profile edit form",
)
SESSION_COUNT = FragmentRegion(
    id="session-count",
    selector="#session-count",
    description="Active session count badge",
)
USER_MATCH_COUNT = FragmentRegion(
    id="user-match-count",
    selector="#user-match-count",
    description="Admin directory match count",
)
AUDIT_MATCH_COUNT = FragmentRegion(
    id="audit-match-count",
    selector="#audit-match-count",
    description="Audit log match count",
)
AUDIT_REFRESH = FragmentRegion(
    id="audit-refresh-control",
    selector="#audit-refresh-control",
    description="Refresh the current audit filters and page",
)
PASSWORD_FORM = FragmentRegion(
    id="password-form-region",
    selector="#password-form-region",
    description="Password change form",
)
SESSION_LIST = FragmentRegion(
    id="session-list",
    selector="#session-list",
    description="Active session list",
)
SECRET_SLOT_MSS = FragmentRegion(
    id="secret-slot-mss",
    selector="#secret-slot-mss",
    description="MSS connection credential slot",
)
SECRET_SLOT_MCSCOP = FragmentRegion(
    id="secret-slot-mcscop",
    selector="#secret-slot-mcscop",
    description="MCS-COP connection credential slot",
)
SECRET_SLOT_POSTGRES = FragmentRegion(
    id="secret-slot-postgres",
    selector="#secret-slot-postgres",
    description="PostgreSQL connection credential slot",
)
SECRET_SLOT_DATABRICKS = FragmentRegion(
    id="secret-slot-databricks",
    selector="#secret-slot-databricks",
    description="Databricks workspace connection credential slot",
)
CONNECTION_STATUS_LIST = FragmentRegion(
    id="connection-status-list",
    selector="#connection-status-list",
    description="Remote connection validation status list",
)
CSV_INSPECTION = FragmentRegion(
    id="pipeline-csv-inspection",
    selector="#pipeline-csv-inspection",
    description="Uploaded CSV schema inspection",
)
CSV_UPLOAD_STATE = FragmentRegion(
    id="pipeline-csv-upload-state",
    selector="#pipeline-csv-upload-state",
    description="CSV upload scan status",
)
PIPELINE_CSV_FILE = FragmentRegion(
    id="pipeline-csv-file",
    selector="#pipeline-csv-file",
    description="CSV upload control",
)
PIPELINE_SAVED_ROUTES = FragmentRegion(
    id="pipeline-saved-routes",
    selector="#pipeline-saved-routes",
    description="Saved pipeline list and latest run summaries",
)
PIPELINE_SOURCE_SCHEMA_SELECT = FragmentRegion(
    id="pipeline-source-schema-select",
    selector="#pipeline-source-schema-select",
    description="Pipeline source schema select",
)
PIPELINE_SOURCE_SELECT = FragmentRegion(
    id="pipeline-source-select",
    selector="#pipeline-source-select",
    description="Pipeline source provider select",
)
PIPELINE_SOURCE_TABLE_SELECT = FragmentRegion(
    id="pipeline-source-table-select",
    selector="#pipeline-source-table-select",
    description="Pipeline source table select",
)
PIPELINE_SOURCE_DATASET_SUGGESTIONS = FragmentRegion(
    id="pipeline-source-dataset-suggestions",
    selector="#pipeline-source-dataset-suggestions",
    description="Pipeline source dataset suggestions",
)
PIPELINE_SOURCE_FILE_SUGGESTIONS = FragmentRegion(
    id="pipeline-source-file-suggestions",
    selector="#pipeline-source-file-suggestions",
    description="Pipeline source file suggestions",
)
PIPELINE_TARGET_SELECT = FragmentRegion(
    id="pipeline-target-select",
    selector="#pipeline-target-select",
    description="Pipeline destination connection select",
)
PIPELINE_TARGET_SCHEMA_SELECT = FragmentRegion(
    id="pipeline-target-schema-select",
    selector="#pipeline-target-schema-select",
    description="Pipeline destination schema select",
)
PIPELINE_TARGET_TABLE_SELECT = FragmentRegion(
    id="pipeline-target-table-select",
    selector="#pipeline-target-table-select",
    description="Pipeline destination table select",
)
PIPELINE_CREATE_KEY_CONTROLS = FragmentRegion(
    id="pipeline-create-key-controls",
    selector="#pipeline-create-key-controls",
    description="Primary-key controls for new PostgreSQL tables",
)
PIPELINE_DATASET_CREATOR = FragmentRegion(
    id="pipeline-dataset-creator",
    selector="#pipeline-dataset-creator",
    description="Foundry destination dataset creator",
)
PIPELINE_PREVIEW_REGION = FragmentRegion(
    id="pipeline-preview-region",
    selector="#pipeline-preview-region",
    description="Pipeline preview refresh region",
)
PIPELINE_SOURCE_NODE = FragmentRegion(
    id="pipeline-source-node",
    selector="#pipeline-source-node",
    description="Pipeline source connector node",
)
PIPELINE_TARGET_NODE = FragmentRegion(
    id="pipeline-target-node",
    selector="#pipeline-target-node",
    description="Pipeline destination connector node",
)
PIPELINE_SOURCE_PROVIDER_LABEL = FragmentRegion(
    id="pipeline-source-provider-label",
    selector="#pipeline-source-provider-label",
    description="Pipeline source provider badge",
)
PIPELINE_TARGET_PROVIDER_LABEL = FragmentRegion(
    id="pipeline-target-provider-label",
    selector="#pipeline-target-provider-label",
    description="Pipeline destination provider badge",
)
PIPELINE_SCHEMA_PREVIEW = FragmentRegion(
    id="pipeline-schema-preview",
    selector="#pipeline-schema-preview",
    description="Pipeline pre-run schema and row-count preview",
)
PIPELINE_RUN_MONITOR = FragmentRegion(
    id="pipeline-run-monitor",
    selector="#pipeline-run-monitor",
    description="Persisted pipeline run status and events",
)
PIPELINE_RUN_CANCEL_DIALOG = FragmentRegion(
    id="pipeline-run-cancel-dialog",
    selector="#pipeline-run-cancel-dialog",
    description="Pipeline run cancellation confirmation dialog",
)
PIPELINE_RUN_FEEDBACK = FragmentRegion(
    id="pipeline-run-feedback",
    selector="#pipeline-run-feedback",
    description="Persistent pipeline launch feedback",
)
PIPELINE_SAVE_NOTICE = FragmentRegion(
    id="pipeline-save-notice",
    selector="#pipeline-save-notice",
    description="Pipeline save confirmation notice",
)
INVITATION_PANEL = FragmentRegion(
    id="invitation-panel",
    selector="#invitation-panel",
    description="Administrator invitation panel",
)
USER_DIRECTORY = FragmentRegion(
    id="user-directory",
    selector="#user-directory",
    description="Administrator user directory",
)
USER_DIRECTORY_BODY = FragmentRegion(
    id="user-directory-body",
    selector="#user-directory-body",
    description="Administrator user directory table body",
)
PROMOTION_DIALOG_FEEDBACK = FragmentRegion(
    id="promotion-dialog-feedback",
    selector="#promotion-dialog-feedback",
    description="Administrator promotion confirmation feedback",
)
AUDIT_RESULTS = FragmentRegion(
    id="audit-results-region",
    selector="#audit-results-region",
    description="Audit log results",
)
AUDIT_RESULTS_LAZY_BODY = FragmentRegion(
    id="audit-results-region-body",
    selector="#audit-results-region-body",
    description="Hedron Lazy inner slot for audit results",
)
AUDIT_RESULTS_BODY = FragmentRegion(
    id="audit-results-body",
    selector="#audit-results-body",
    description="Audit log results table body",
)
SECURITY_ACTIVITY = FragmentRegion(
    id="security-activity",
    selector="#security-activity",
    description="Recent security activity",
)
SECURITY_ACTIVITY_LAZY_BODY = FragmentRegion(
    id="security-activity-body",
    selector="#security-activity-body",
    description="Hedron Lazy inner slot for security activity",
)
