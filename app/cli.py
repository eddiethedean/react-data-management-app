from __future__ import annotations

import argparse
import getpass
import json
import os
import pwd
import sys

from sqlalchemy import select

from app.config import get_settings
from app.database import SessionLocal, sqlite_worker_lock
from app.models import User, UserStatus, utcnow
from app.schema import assert_schema_current, current_revision, head_revision, upgrade_schema
from app.security.email import normalize_email
from app.security.passwords import PasswordPolicyError, PasswordService, validate_password
from app.server import run_server
from app.services.auth import ensure_default_roles, revoke_all_sessions
from app.services.auth_common import lock_administrator_role
from app.services.demo import seed_demo_connections
from app.services.mailer import deliver_pending, retry_failed
from app.services.operator_reconciliation import (
    OPERATOR_RECONCILIATION_PROVIDERS,
    list_operator_reconciliations,
    record_operator_reconciliation,
)


def create_admin(email: str, password: str | None = None) -> int:
    settings = get_settings()
    assert_schema_current()
    with SessionLocal() as db:
        ensure_default_roles(db)
        canonical, original = normalize_email(email, settings)
        validated = None
        if settings.authentication_mode == "local_password":
            if password is None:
                password = getpass.getpass("Password: ")
                confirmation = getpass.getpass("Confirm password: ")
                if password != confirmation:
                    print("Passwords do not match.", file=sys.stderr)
                    return 2
            try:
                validated = validate_password(
                    password,
                    email=canonical,
                    blocklist_path=settings.password_blocklist_path,
                )
            except PasswordPolicyError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        password_hash = PasswordService(settings).hash(validated) if validated is not None else None
        role = lock_administrator_role(db)
        existing = db.scalar(select(User).where(User.email == canonical))
        if existing:
            existing.password_hash = password_hash
            existing.password_changed_at = utcnow() if validated is not None else None
            existing.email_verified_at = existing.email_verified_at or utcnow()
            existing.status = UserStatus.ACTIVE.value
            existing.failed_login_attempts = 0
            existing.locked_until = None
            existing.security_version += 1
            revoke_all_sessions(db, existing)
            if role and role not in existing.roles:
                existing.roles.append(role)
            user = existing
        else:
            user = User(
                email=canonical,
                email_original=original,
                email_verified_at=utcnow(),
                status=UserStatus.ACTIVE.value,
                password_hash=password_hash,
                password_changed_at=utcnow() if validated is not None else None,
                roles=[role] if role else [],
            )
            db.add(user)
        db.commit()
        print(f"Administrator ready: {user.email_original}")
    return 0


def seed_demo_connections_for_user(email: str, *, replace: bool = False) -> int:
    settings = get_settings()
    assert_schema_current()
    if settings.is_production:
        print("Fake demo credentials cannot be seeded in production.", file=sys.stderr)
        return 2
    with SessionLocal() as db:
        canonical, _ = normalize_email(email, settings)
        user = db.scalar(select(User).where(User.email == canonical))
        if user is None:
            print(f"No Data Mover account exists for {canonical}.", file=sys.stderr)
            return 2
        result = seed_demo_connections(db, settings, user=user, replace=replace)
    seeded = ", ".join(result.seeded) or "none"
    refreshed = ", ".join(result.refreshed) or "none"
    revalidated = ", ".join(result.revalidated) or "none"
    skipped = ", ".join(result.skipped) or "none"
    print(
        f"Fake demo connections ready for {canonical}: "
        f"seeded={seeded}; refreshed={refreshed}; "
        f"revalidated={revalidated}; skipped={skipped}"
    )
    return 0


def _operator_identity() -> tuple[int, str | None]:
    uid = os.geteuid()
    try:
        return uid, pwd.getpwuid(uid).pw_name
    except KeyError:
        return uid, None


def main() -> None:
    parser = argparse.ArgumentParser(prog="access-registry")
    subparsers = parser.add_subparsers(dest="command", required=True)
    admin_parser = subparsers.add_parser("create-admin", help="Create or promote an administrator")
    admin_parser.add_argument("--email", required=True)
    admin_parser.add_argument(
        "--password-env",
        help="Read the password from this environment variable instead of an interactive prompt",
    )
    demo_connections_parser = subparsers.add_parser(
        "seed-demo-connections",
        help="Add fake encrypted connection credentials to a development account",
    )
    demo_connections_parser.add_argument("--email", required=True)
    demo_connections_parser.add_argument(
        "--replace",
        action="store_true",
        help="Replace existing connection credentials with fake demo values",
    )
    migrate_parser = subparsers.add_parser("migrate", help="Upgrade the database schema to head")
    migrate_parser.add_argument(
        "--adopt-existing",
        action="store_true",
        help="Stamp a verified pre-Alembic Data Mover schema before upgrading",
    )
    subparsers.add_parser("schema-status", help="Show the current and expected schema revisions")
    submissions_parser = subparsers.add_parser(
        "submissions", help="Control new transfer and diagnostic submissions for this database"
    )
    submissions_parser.add_argument("action", choices=("status", "pause", "resume"))
    release_parser = subparsers.add_parser(
        "release-databricks-target",
        help="Release a Databricks table lock that recovery could not clear",
    )
    release_parser.add_argument("--run-id", required=True)
    release_parser.add_argument(
        "--destination-checked",
        action="store_true",
        required=True,
        help="Confirm that you checked the table and that no Data Mover query is still running",
    )
    list_reconciliation_parser = subparsers.add_parser(
        "list-reconciliation-runs", help="List PostgreSQL and Foundry runs awaiting review"
    )
    list_reconciliation_parser.add_argument("--provider", choices=OPERATOR_RECONCILIATION_PROVIDERS)
    list_reconciliation_parser.add_argument(
        "--run-id", help="Find one run, including a reviewed diagnostic with pending cleanup"
    )
    reconcile_parser = subparsers.add_parser(
        "record-reconciliation", help="Record an operator's review of a PostgreSQL or Foundry run"
    )
    reconcile_parser.add_argument("--run-id", required=True)
    reconcile_parser.add_argument(
        "--destination-checked",
        action="store_true",
        required=True,
        help="Confirm that you inspected the destination and reviewed the uncertain outcome",
    )
    diagnostic_cleanup_parser = subparsers.add_parser(
        "confirm-diagnostic-cleanup",
        help="Record manual diagnostic scratch cleanup and release the tracked resource hold",
    )
    diagnostic_cleanup_parser.add_argument("--resource-id", required=True)
    diagnostic_cleanup_parser.add_argument(
        "--cleanup-confirmed",
        action="store_true",
        required=True,
        help=(
            "Confirm that you verified the exact scratch target, completed cleanup or confirmed "
            "its absence, and checked that no diagnostic operation is still using it"
        ),
    )
    subparsers.add_parser("send-email", help="Deliver queued email")
    retry_parser = subparsers.add_parser(
        "retry-email", help="Requeue dead-lettered email for another delivery cycle"
    )
    retry_parser.add_argument("--message-id", help="Retry only this outbox message")
    retry_parser.add_argument("--limit", type=int, default=20)
    serve_parser = subparsers.add_parser(
        "serve", help="Run locally or through the Posit Workbench proxy"
    )
    serve_parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    serve_parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    serve_parser.add_argument("--reload", action="store_true")
    serve_parser.add_argument(
        "--discover",
        action="store_true",
        help="Request bind-then-discover from Posit Workbench",
    )
    args = parser.parse_args()

    if args.command == "create-admin":
        password = None
        if args.password_env:
            password = os.environ.get(args.password_env)
            if password is None:
                print(f"Environment variable {args.password_env!r} is not set.", file=sys.stderr)
                raise SystemExit(2)
        raise SystemExit(create_admin(args.email, password=password))
    if args.command == "seed-demo-connections":
        raise SystemExit(seed_demo_connections_for_user(args.email, replace=args.replace))
    if args.command == "migrate":
        upgrade_schema(adopt_existing=args.adopt_existing)
        print(f"Database schema upgraded to {head_revision()}.")
    if args.command == "schema-status":
        print(f"Current: {current_revision() or 'none'}")
        print(f"Head:    {head_revision()}")
    if args.command == "submissions":
        from sqlalchemy import func

        from app.models import LiveDiagnosticRun, PipelineRun
        from app.services.pipeline_state import ACTIVE_STATUSES
        from app.services.submission_admission import set_submissions_paused, submissions_paused

        assert_schema_current()
        with SessionLocal() as db:
            if args.action != "status":
                set_submissions_paused(db, paused=args.action == "pause")
            paused = submissions_paused(db)
            transfers = db.scalar(
                select(func.count())
                .select_from(PipelineRun)
                .where(PipelineRun.status.in_(ACTIVE_STATUSES))
            )
            diagnostics = db.scalar(
                select(func.count())
                .select_from(LiveDiagnosticRun)
                .where(LiveDiagnosticRun.active_slot == "deployment")
            )
        print("New submissions are paused." if paused else "New submissions are open.")
        print(f"Queued or active transfers: {transfers}. Active diagnostic suites: {diagnostics}.")
    if args.command == "release-databricks-target":
        from app.services.databricks_publication import release_publication_target

        assert_schema_current()
        with SessionLocal() as db:
            try:
                record = release_publication_target(db, run_id=args.run_id, actor=None)
            except (LookupError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc
            print(f"Table lock released. Staging table, if it remains: {record.staging_name}")
    if args.command == "list-reconciliation-runs":
        assert_schema_current()
        with SessionLocal() as db:
            print(
                json.dumps(
                    list_operator_reconciliations(db, provider=args.provider, run_id=args.run_id),
                    indent=2,
                )
            )
    if args.command == "record-reconciliation":
        assert_schema_current()
        operator_uid, operator_account = _operator_identity()
        with SessionLocal() as db:
            try:
                recorded = record_operator_reconciliation(
                    db,
                    run_id=args.run_id,
                    operator_uid=operator_uid,
                    operator_account=operator_account,
                )
            except (LookupError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc
        if recorded:
            print(f"Reconciliation review recorded for run {args.run_id}.")
        else:
            print(f"No reconciliation review is pending for run {args.run_id}.")
    if args.command == "confirm-diagnostic-cleanup":
        from app.services.live_diagnostics import confirm_diagnostic_cleanup_as_operator

        assert_schema_current()
        operator_uid, operator_account = _operator_identity()
        with SessionLocal() as db:
            try:
                confirmed = confirm_diagnostic_cleanup_as_operator(
                    db,
                    resource_id=args.resource_id,
                    operator_uid=operator_uid,
                    operator_account=operator_account,
                )
            except (LookupError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc
        if confirmed:
            print(f"Diagnostic cleanup confirmed for resource {args.resource_id}. Hold released.")
        else:
            print(f"No cleanup hold is pending for resource {args.resource_id}.")
    if args.command == "send-email":
        assert_schema_current()
        settings = get_settings()
        try:
            with sqlite_worker_lock(settings.database_url, "email"):
                with SessionLocal() as db:
                    delivered = deliver_pending(db, settings)
                    print(f"Delivered {delivered} message(s).")
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
    if args.command == "retry-email":
        assert_schema_current()
        if args.limit < 1 or args.limit > 200:
            parser.error("retry-email requires limit 1..200")
        with SessionLocal() as db:
            requeued = retry_failed(db, message_id=args.message_id, limit=args.limit)
        print(f"Requeued {requeued} message(s).")
    if args.command == "serve":
        run_server(host=args.host, port=args.port, reload=args.reload, discover=args.discover)


if __name__ == "__main__":
    main()
