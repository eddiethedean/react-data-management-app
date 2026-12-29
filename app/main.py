"""FastAPI application factory for Data Mover."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi_workbench import resolve_deployment
from pydantic import BaseModel
from sqlalchemy import text
from starlette._utils import get_route_path
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from app import APP_VERSION
from app.api import diagnostic_report_api
from app.api import router as react_api_router
from app.application.feedback import request_failure
from app.config import Settings, get_settings
from app.connectors.errors import UnsupportedCsvTimestampError
from app.dependencies import clear_auth_cookies, set_auth_cookies, set_session_csrf_cookie
from app.domain.csv_inference import CsvTimestampPrecisionError
from app.infrastructure.http_mount import redirect_path, validate_connect_request
from app.logging_config import (
    bind_reference,
    bind_request_id,
    clear_request_id,
    configure_logging,
    log_event,
    safe_exception_traceback,
)
from app.operational_errors import collect_operational_errors, persist_operational_errors
from app.scheduled_events import midnight_event_scheduler
from app.schema import assert_schema_current
from app.services.auth import ensure_default_roles
from app.services.pipeline_state import ActiveRunError
from app.services.secrets import ConnectionNotConfiguredError
from app.services.submission_admission import SubmissionsPaused
from app.ui.react_shell import MountedStaticFiles, react_shell_response, should_serve_react

settings = get_settings()
configure_logging(level=settings.log_level, log_format=settings.log_format)
log = logging.getLogger(__name__)
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
_PROMOTION_OUTCOME_UNKNOWN = (
    "Refresh the Team directory to check whether the account was promoted. "
    "If the problem continues, share the reference with your administrator."
)


def _safe_request_id(value: str) -> str:
    return value if REQUEST_ID_PATTERN.fullmatch(value) else str(uuid.uuid4())


def _log_admission_failure(*, request_id: str, reference_id: str, method: str, path: str) -> None:
    bind_request_id(request_id)
    bind_reference(reference_id=reference_id)
    try:
        log_event(
            log,
            "http.request.completed",
            outcome="error",
            request_id=request_id,
            reference_id=reference_id,
            method=method,
            path=path,
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
            duration_ms=0,
        )
    finally:
        clear_request_id()


async def _admission_response(scope: dict, receive, send) -> None:
    """Return a referenceable response when runtime admission is unavailable."""

    headers = dict(scope.get("headers", ()))
    supplied = headers.get(b"x-request-id", b"")
    request_id = _safe_request_id(supplied.decode("latin-1", errors="ignore"))
    reference_id = f"ref-{uuid.uuid4().hex[:16]}"
    path = get_route_path(scope)
    _log_admission_failure(
        request_id=request_id,
        reference_id=reference_id,
        method=str(scope.get("method", "")),
        path=path,
    )
    response = Response(
        content=f"Data Mover is temporarily unavailable. Reference: {reference_id}.",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        media_type="text/plain",
        headers={
            "X-Request-ID": request_id,
            "X-Support-Reference": reference_id,
            "Cache-Control": "no-store",
        },
    )
    await response(scope, receive, send)


def _service_unavailable_response(request: Request) -> Response:
    """Return the same referenceable admission response from request middleware."""

    request_id = _safe_request_id(request.headers.get("x-request-id", ""))
    reference_id = f"ref-{uuid.uuid4().hex[:16]}"
    _log_admission_failure(
        request_id=request_id,
        reference_id=reference_id,
        method=request.method,
        path=request.url.path,
    )
    return Response(
        content=f"Data Mover is temporarily unavailable. Reference: {reference_id}.",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        media_type="text/plain",
        headers={
            "X-Request-ID": request_id,
            "X-Support-Reference": reference_id,
            "Cache-Control": "no-store",
        },
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    from app.database import engine, stable_session_factory
    from app.infrastructure.runtime import ExecutionRuntime
    from app.services.pipeline_tasks import abort_legacy_startup, begin_legacy_startup

    cfg = get_settings()
    startup_token = await begin_legacy_startup()
    app.state.settings = cfg
    app.state.ready = False
    app.state.runtime_lifecycle = "starting"
    try:
        from app.connectors.registry import load_builtin_connectors

        app.state.connectors = load_builtin_connectors(demo=cfg.is_demo_mode, settings=cfg)
        app.state.connectors.validate_writer_settings(cfg)
        app.state.execution = ExecutionRuntime(
            cfg, stable_session_factory(), app.state.connectors.snapshot(cfg)
        )
        if cfg.app_env != "test":
            assert_schema_current()
            if cfg.data_mover_mode == "real" and cfg.pipeline_apply_internal_ca_fix:
                from app.connectors.tls import apply_internal_ca_fix

                apply_internal_ca_fix()
        with app.state.execution.sessions() as db:
            ensure_default_roles(db)
            if cfg.is_demo_mode:
                from app.services.catalogs import clear_demo_catalog_cache
                from app.services.demo import restore_demo_foundry_datasets

                clear_demo_catalog_cache(db)
                restore_demo_foundry_datasets(db, cfg, app.state.connectors)
        pipeline_stop_event = threading.Event()
        app.state.pipeline_stop_event = pipeline_stop_event
        app.state.execution.stop_event = pipeline_stop_event
        from app.services.pipeline_tasks import install_legacy_runtime

        install_legacy_runtime(app.state.execution, transition_token=startup_token)
        startup_token = None
        app.state.ready = True
        app.state.runtime_lifecycle = "accepting"
    except BaseException:
        app.state.ready = False
        if getattr(app.state, "execution", None) is not None:
            app.state.execution.begin_shutdown()
        app.state.runtime_lifecycle = "closed"
        if startup_token is not None:
            abort_legacy_startup(startup_token)
        raise
    from app.services.pipeline_tasks import release_legacy_runtime

    background_runtime = None
    try:
        if cfg.app_env != "test":
            from app.services.pipeline_tasks import start_background_runtime

            background_runtime = start_background_runtime(app.state.execution)
    except BaseException:
        app.state.ready = False
        app.state.execution.begin_shutdown()
        from app.services.pipeline_tasks import mark_legacy_runtime_closed

        mark_legacy_runtime_closed(app.state.execution)
        app.state.runtime_lifecycle = "closed"
        raise
    body_error: BaseException | None = None
    try:
        async with midnight_event_scheduler(cfg.scheduled_event_timezone):
            yield
    except BaseException as exc:
        body_error = exc
    finally:
        app.state.ready = False
        app.state.runtime_lifecycle = "draining"
        from app.services.pipeline_tasks import (
            drain_background_runtime,
            mark_legacy_runtime_closed,
            raise_runtime_shutdown_outcome,
        )

        drain_error: BaseException | None = None
        drain_outcome = None
        disposal_error: BaseException | None = None
        try:
            drain_outcome = await drain_background_runtime(background_runtime, app.state.execution)
        except BaseException as exc:
            drain_error = exc
        else:
            drain_error = drain_outcome.drain_error
        if drain_error is None:
            try:
                engine.dispose()
            except BaseException as exc:
                disposal_error = exc
            else:
                release_legacy_runtime(app.state.execution)
        if drain_error is not None or disposal_error is not None:
            mark_legacy_runtime_closed(app.state.execution)
        try:
            raise_runtime_shutdown_outcome(
                body_error=body_error,
                drain_error=drain_error,
                drain_outcome=drain_outcome,
                disposal_error=disposal_error,
            )
        finally:
            app.state.runtime_lifecycle = "closed"


def create_app(settings_override=None) -> FastAPI:
    """Compose an independent app instance for tests and embedded deployments.

    ``app.main:app`` remains the production entrypoint. A caller that needs a
    second instance supplies settings explicitly; it receives its own
    database runtime, connector registry, startup state, and dependency
    override rather than rebinding module globals.
    """

    if settings_override is None:
        return app
    from contextlib import asynccontextmanager

    from app.bootstrap import compose_application
    from app.config import get_settings as settings_dependency
    from app.infrastructure.runtime import ExecutionRuntime
    from app.services.auth import ensure_default_roles

    composition = compose_application(settings_override)

    @asynccontextmanager
    async def composed_lifespan(instance: FastAPI):
        from app.services.pipeline_tasks import (
            drain_background_runtime,
            raise_runtime_shutdown_outcome,
        )

        instance.state.ready = False
        instance.state.runtime_lifecycle = "starting"
        runtime = composition.execution
        background_runtime = None
        body_error: BaseException | None = None
        try:
            if not runtime.is_accepting():
                if not runtime.lifetime.is_idle():
                    raise RuntimeError("The previous composed runtime did not finish draining.")
                runtime = ExecutionRuntime(
                    settings_override, composition.database.sessions, composition.connectors
                )
                composition.execution = runtime
            instance.state.execution = runtime
            instance.state.settings = settings_override
            instance.state.database = composition.database
            instance.state.connectors = composition.connectors
            composition.connectors.validate_writer_settings(settings_override)
            if settings_override.app_env != "test":
                assert_schema_current(composition.database.engine)
                if (
                    settings_override.data_mover_mode == "real"
                    and settings_override.pipeline_apply_internal_ca_fix
                ):
                    from app.connectors.tls import apply_internal_ca_fix

                    apply_internal_ca_fix()
            with composition.database.session() as db:
                ensure_default_roles(db)
                if settings_override.is_demo_mode:
                    from app.services.catalogs import clear_demo_catalog_cache

                    clear_demo_catalog_cache(db)
            instance.state.pipeline_stop_event = runtime.stop_event
            if settings_override.app_env != "test":
                from app.services.pipeline_tasks import start_background_runtime

                background_runtime = start_background_runtime(runtime)
            instance.state.ready = True
            instance.state.runtime_lifecycle = "accepting"
            yield
        except BaseException as exc:
            body_error = exc
        finally:
            instance.state.ready = False
            instance.state.runtime_lifecycle = "draining"
            drain_error: BaseException | None = None
            drain_outcome = None
            disposal_error: BaseException | None = None
            try:
                drain_outcome = await drain_background_runtime(background_runtime, runtime)
            except BaseException as exc:
                drain_error = exc
            else:
                drain_error = drain_outcome.drain_error
            if drain_error is None:
                try:
                    composition.close()
                except BaseException as exc:
                    disposal_error = exc
            try:
                raise_runtime_shutdown_outcome(
                    body_error=body_error,
                    drain_error=drain_error,
                    drain_outcome=drain_outcome,
                    disposal_error=disposal_error,
                )
            finally:
                instance.state.runtime_lifecycle = "closed"

    instance = _build_app(settings_override, composed_lifespan)
    instance.state.composition = composition

    def composed_settings(request: Request):
        return getattr(request.state, "settings", settings_override)

    instance.dependency_overrides[settings_dependency] = composed_settings
    return instance


UI_API_PREFIX = "/api/ui/v1"
API_MULTIPART_PARTS_LIMIT = 16
API_FORM_FIELDS_LIMIT = 256
API_REQUEST_BODY_LIMIT = 10 * 1024 * 1024
API_MULTIPART_BODY_LIMIT = 6 * 1024 * 1024
API_RESPONSE_BODY_LIMIT = 10 * 1024 * 1024
API_REQUEST_DEADLINE_SECONDS = 120


def _is_ui_api_path(path: str) -> bool:
    return path == UI_API_PREFIX or path.startswith(UI_API_PREFIX + "/")


class _MultipartPartsExceeded(MultiPartException):
    pass


class _BudgetedMultipartParser(MultiPartParser):
    """Count both file and field parts at the parser's part boundary."""

    _part_count = 0

    def on_part_begin(self) -> None:
        self._part_count += 1
        if self._part_count > API_MULTIPART_PARTS_LIMIT:
            raise _MultipartPartsExceeded("Too many multipart parts.")
        super().on_part_begin()


async def _send_api_budget_error(scope, send, *, status_code: int, code: str, message: str) -> None:
    reference_id = f"ref-{uuid.uuid4().hex[:16]}"
    request_id = _safe_request_id(
        next(
            (
                value.decode("latin-1", errors="ignore")
                for name, value in scope.get("headers", ())
                if bytes(name).lower() == b"x-request-id"
            ),
            "",
        )
    )
    body = json.dumps({"detail": message, "error_code": code, "reference_id": reference_id}).encode(
        "utf-8"
    )
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"x-request-id", request_id.encode("ascii")),
        (b"x-support-reference", reference_id.encode("ascii")),
        (
            b"content-security-policy",
            b"default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        ),
    ]
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def _buffer_api_request(scope, receive, send):
    """Bound API bodies before FastAPI or multipart parsing consumes them."""
    path = get_route_path(scope)
    if not _is_ui_api_path(path) or scope.get("method") in {"GET", "HEAD", "OPTIONS"}:
        return receive, False
    headers = [(bytes(name).lower(), bytes(value)) for name, value in scope.get("headers", ())]
    lengths = [value for name, value in headers if name == b"content-length"]
    content_type = next(
        (value.decode("latin-1").lower() for name, value in headers if name == b"content-type"), ""
    )
    media_type = content_type.split(";", 1)[0].strip()
    is_multipart = media_type == "multipart/form-data"
    maximum = (
        API_MULTIPART_BODY_LIMIT
        if is_multipart and path == UI_API_PREFIX + "/uploads/csv"
        else API_REQUEST_BODY_LIMIT
    )
    if lengths:
        try:
            declared = [int(value) for value in lengths]
        except ValueError:
            await _send_api_budget_error(
                scope,
                send,
                status_code=400,
                code="invalid_content_length",
                message="The request could not be read.",
            )
            return None, True
        if len(set(declared)) != 1 or declared[0] < 0:
            await _send_api_budget_error(
                scope,
                send,
                status_code=400,
                code="invalid_content_length",
                message="The request could not be read.",
            )
            return None, True
        if declared[0] > maximum:
            await _send_api_budget_error(
                scope,
                send,
                status_code=413,
                code="request_too_large",
                message="The request is larger than the allowed size.",
            )
            return None, True

    messages = []
    size = 0
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            messages.append(message)
            break
        if message.get("type") != "http.request":
            messages.append(message)
            continue
        size += len(message.get("body", b""))
        if size > maximum:
            await _send_api_budget_error(
                scope,
                send,
                status_code=413,
                code="request_too_large",
                message="The request is larger than the allowed size.",
            )
            return None, True
        messages.append(message)
        if not message.get("more_body", False):
            break

    def replay_receive():
        index = 0

        async def replay():
            nonlocal index
            if index < len(messages):
                message = messages[index]
                index += 1
                return message
            return await receive()

        return replay

    if is_multipart:
        parsed_request = Request(scope, receive=replay_receive())
        parser = _BudgetedMultipartParser(
            parsed_request.headers,
            parsed_request.stream(),
            max_files=API_MULTIPART_PARTS_LIMIT,
            max_fields=API_FORM_FIELDS_LIMIT,
            max_part_size=maximum,
        )
        try:
            form = await parser.parse()
        except _MultipartPartsExceeded:
            await _send_api_budget_error(
                scope,
                send,
                status_code=413,
                code="too_many_multipart_parts",
                message="The multipart request contains too many parts.",
            )
            return None, True
        except (MultiPartException, ValueError):
            await _send_api_budget_error(
                scope,
                send,
                status_code=400,
                code="invalid_multipart",
                message="The multipart request could not be read.",
            )
            return None, True
        await form.close()
    return replay_receive(), False


async def _run_api_with_budget(scope, receive, send, application, *, timeout: float) -> None:
    complete = asyncio.Event()
    response_messages = []
    response_size = 0

    async def buffered_send(message) -> None:
        nonlocal response_size
        message_type = message.get("type")
        if message_type == "http.response.start":
            response_messages.append(message)
            return
        if message_type == "http.response.body":
            response_messages.append(message)
            response_size += len(message.get("body", b""))
            if message.get("more_body", False):
                return
            if response_size > API_RESPONSE_BODY_LIMIT:
                response_messages.clear()
                await _send_api_budget_error(
                    scope,
                    send,
                    status_code=500,
                    code="response_too_large",
                    message="The response exceeded the allowed size.",
                )
            else:
                for item in response_messages:
                    await send(item)
            complete.set()
            return
        await send(message)

    task = asyncio.create_task(application(scope, receive, buffered_send))
    completion = asyncio.create_task(complete.wait())
    done, _ = await asyncio.wait(
        {task, completion},
        timeout=timeout,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if completion in done:
        # A response has reached the client. Durable background work scheduled
        # after the response body is no longer covered by the HTTP deadline.
        await task
        return
    if task in done:
        completion.cancel()
        await task
        return
    task.cancel()
    completion.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await _send_api_budget_error(
        scope,
        send,
        status_code=504,
        code="request_timeout",
        message="The request exceeded its time limit. Retry after checking the current operation status.",
    )


class RuntimeOwnershipMiddleware:
    """Capture one runtime and admission for the complete downstream ASGI call."""

    def __init__(self, application) -> None:
        self.application = application

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.application(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        app = scope.get("app", self.application)
        app_state = getattr(app, "state", None)
        if app_state is None:
            await self.application(scope, receive, send)
            return
        lifecycle = getattr(app_state, "runtime_lifecycle", None)
        path = get_route_path(scope)
        is_liveness = path == "/health"
        if lifecycle not in {"accepting", "draining", "fixture"} and not is_liveness:
            await _admission_response(scope, receive, send)
            return
        execution = (
            getattr(app_state, "execution", None)
            if lifecycle in {"accepting", "draining", "fixture"}
            else None
        )
        if lifecycle in {"accepting", "draining"} and execution is None and not is_liveness:
            await _admission_response(scope, receive, send)
            return
        if execution is None:
            await self.application(scope, receive, send)
            return

        from app.connectors.registry import bind_registry, unbind_registry
        from app.database import bind_runtime, unbind_runtime
        from app.infrastructure.runtime import RuntimeAdmissionError

        runtime_token = bind_runtime(execution)
        state_settings = getattr(app_state, "settings", None)
        captured_settings = (
            state_settings if lifecycle == "fixture" else execution.execution_settings
        )
        registry_token = bind_registry(execution.connectors, captured_settings)
        state["execution"] = execution
        state["settings"] = captured_settings
        state["runtime_bound"] = True
        operation = None
        operation_entered = False
        try:
            if not is_liveness:
                operation = execution.operation_scope()
                try:
                    operation.__enter__()
                except RuntimeAdmissionError:
                    operation = None
                    await _admission_response(scope, receive, send)
                    return
                operation_entered = True
            with collect_operational_errors() as errors:
                try:
                    try:
                        request_started = asyncio.get_running_loop().time()
                        async with asyncio.timeout(API_REQUEST_DEADLINE_SECONDS):
                            bounded_receive, rejected = await _buffer_api_request(
                                scope, receive, send
                            )
                    except TimeoutError:
                        await _send_api_budget_error(
                            scope,
                            send,
                            status_code=504,
                            code="request_timeout",
                            message="The request exceeded its time limit.",
                        )
                        return
                    if rejected:
                        return
                    if _is_ui_api_path(path):
                        remaining = max(
                            0.0,
                            API_REQUEST_DEADLINE_SECONDS
                            - (asyncio.get_running_loop().time() - request_started),
                        )
                        if remaining <= 0:
                            await _send_api_budget_error(
                                scope,
                                send,
                                status_code=504,
                                code="request_timeout",
                                message="The request exceeded its time limit.",
                            )
                        else:
                            await _run_api_with_budget(
                                scope,
                                bounded_receive,
                                send,
                                self.application,
                                timeout=remaining,
                            )
                    else:
                        await self.application(scope, bounded_receive, send)
                finally:
                    if errors is not None and errors.has_events() and operation_entered:
                        from app.services.audit import client_ip

                        request = Request(scope)
                        route = getattr(scope.get("route"), "path", "")
                        source_ip = client_ip(request)
                        user_id = state.get("audit_user_id", "")
                        await execution.run_owned_sync(
                            lambda: persist_operational_errors(
                                errors,
                                execution.sessions,
                                route=route,
                                source_ip=source_ip,
                                user_id=user_id,
                            )
                        )
        finally:
            if operation is not None and operation_entered:
                operation.__exit__(*sys.exc_info())
            unbind_runtime(runtime_token)
            unbind_registry(registry_token)


async def security_and_session_middleware(request: Request, call_next):
    state = request.app.state
    lifecycle = getattr(state, "runtime_lifecycle", None)
    owner_active = lifecycle in {"accepting", "draining", "fixture"}
    execution = getattr(request.state, "execution", None)
    if execution is None:
        execution = getattr(state, "execution", None) if owner_active else None
    if not validate_connect_request(request):
        return PlainTextResponse("Invalid Posit Connect application mount.", status_code=400)
    route_path = get_route_path(request.scope)
    is_liveness = route_path == "/health"
    if lifecycle not in {"accepting", "draining", "fixture"} and not is_liveness:
        return _service_unavailable_response(request)
    if owner_active and execution is None and not is_liveness:
        return _service_unavailable_response(request)
    active_settings = getattr(request.state, "settings", None) or (
        getattr(state, "settings", None) if owner_active else None
    )
    if active_settings is None and not is_liveness:
        return _service_unavailable_response(request)
    active_settings = active_settings or get_settings()
    from app.connectors.registry import bind_registry, unbind_registry
    from app.database import bind_runtime, unbind_runtime

    owns_binding = not getattr(request.state, "runtime_bound", False)
    runtime_token = bind_runtime(execution) if owns_binding else None
    registry_token = (
        bind_registry(
            execution.connectors
            if execution is not None
            else (getattr(state, "connectors", None) if owner_active else None),
            active_settings,
        )
        if owns_binding
        else None
    )
    request.state.execution = execution
    supplied_request_id = request.headers.get("x-request-id", "")
    request.state.request_id = (
        supplied_request_id
        if REQUEST_ID_PATTERN.fullmatch(supplied_request_id)
        else str(uuid.uuid4())
    )
    request.state.support_reference = f"ref-{uuid.uuid4().hex[:16]}"
    bind_request_id(request.state.request_id)
    bind_reference(reference_id=request.state.support_reference)
    started = time.perf_counter()
    request.state.request_started_at = started
    try:
        response = (
            react_shell_response(request)
            if should_serve_react(request)
            else await call_next(request)
        )
        rotated = getattr(request.state, "rotated_tokens", None)
        if not getattr(request.state, "auth_cookies_cleared", False):
            if rotated:
                set_auth_cookies(response, rotated, active_settings, request)
            else:
                csrf_session = getattr(request.state, "session_csrf_proof", None)
                if csrf_session is not None:
                    set_session_csrf_cookie(response, request, active_settings, csrf_session)
        response.headers["X-Request-ID"] = request.state.request_id
        if response.status_code >= 400:
            response.headers["X-Support-Reference"] = request.state.support_reference
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
            "form-action 'self'"
        )
        if not route_path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-store"
        if active_settings.is_production:
            hsts = "max-age=31536000"
            if active_settings.hsts_include_subdomains:
                hsts += "; includeSubDomains"
            response.headers["Strict-Transport-Security"] = hsts
        duration_ms = int((time.perf_counter() - started) * 1000)
        log_event(
            log,
            "http.request.completed",
            outcome="success" if response.status_code < 400 else "error",
            reference_id=request.state.support_reference,
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=duration_ms,
            **getattr(request.state, "operational_error_facts", {}),
        )
        return response
    except Exception as exc:
        return await friendly_unexpected_errors(request, exc)
    finally:
        clear_request_id()
        if owns_binding:
            unbind_runtime(runtime_token)
            unbind_registry(registry_token)


def _is_promotion_request(request: Request) -> bool:
    return (
        request.method == "POST"
        and getattr(request.scope.get("route"), "path", None)
        == "/api/ui/v1/admin/users/{user_id}/promote"
    )


def _browser_request(request: Request) -> bool:
    return not _is_ui_api_path(get_route_path(request.scope)) and (
        "text/html" in request.headers.get("accept", "")
    )


def _request_error(
    request: Request,
    message: str,
    *,
    status_code: int,
    headers: Mapping[str, str] | None = None,
    reference_id: str | None = None,
    code: str | None = None,
) -> Response:
    reference_id = reference_id or getattr(request.state, "support_reference", "")
    if _browser_request(request):
        text_body = f"{message} Reference: {reference_id}." if reference_id else message
        return PlainTextResponse(text_body, status_code=status_code, headers=headers)
    return JSONResponse(
        {"detail": message, "reference_id": reference_id} | ({"code": code} if code else {}),
        status_code=status_code,
        headers=headers,
    )


async def friendly_http_errors(request: Request, exc: StarletteHTTPException) -> Response:
    request.state.operational_error_facts = {
        "exception_type": type(exc).__name__,
        "error_code": f"http_{exc.status_code}",
    }
    if exc.status_code == 401 and _browser_request(request):
        next_path = get_route_path(request.scope)
        if request.url.query:
            next_path += f"?{request.url.query}"
        login_path = f"/login?{urlencode({'next': next_path})}"
        response = RedirectResponse(redirect_path(request, login_path), status_code=303)
        clear_auth_cookies(response, request.state.settings, request)
        return response
    if (
        exc.status_code == 404
        and request.method in {"GET", "HEAD"}
        and _browser_request(request)
        and not isinstance(request.scope.get("endpoint"), MountedStaticFiles)
    ):
        return react_shell_response(request, status_code=404)
    detail = exc.detail if isinstance(exc.detail, str) else "The request could not be completed."
    if exc.status_code >= 500 and (_browser_request(request) or _is_promotion_request(request)):
        detail = (
            _PROMOTION_OUTCOME_UNKNOWN
            if _is_promotion_request(request)
            else request_failure().message
        )
    return _request_error(request, detail, status_code=exc.status_code, headers=exc.headers)


async def submissions_paused_error(request: Request, exc: SubmissionsPaused) -> Response:
    return await friendly_http_errors(request, HTTPException(status_code=409, detail=str(exc)))


async def active_run_error(request: Request, exc: ActiveRunError) -> Response:
    request.state.operational_error_facts = {
        "exception_type": type(exc).__name__,
        "error_code": exc.code,
    }
    return _request_error(request, str(exc), status_code=409, code=exc.code)


async def connection_not_configured_error(
    request: Request, exc: ConnectionNotConfiguredError
) -> Response:
    del exc
    return await friendly_http_errors(
        request,
        HTTPException(
            status_code=409,
            detail="This connection is not set up. Add its credentials in Connections, then try again.",
        ),
    )


async def csv_timestamp_precision_error(
    request: Request, exc: CsvTimestampPrecisionError | UnsupportedCsvTimestampError
) -> Response:
    return await friendly_http_errors(request, HTTPException(status_code=422, detail=str(exc)))


async def friendly_validation_errors(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    # These are Pydantic error codes, never the submitted input or raw message.
    error_types = sorted({str(item.get("type", "unknown")) for item in errors})
    missing_fields = sorted(
        {
            str(item["loc"][1])
            for item in errors
            if item.get("type") == "missing"
            and len(item.get("loc", ())) == 2
            and item["loc"][0] in {"body", "query", "path"}
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(item["loc"][1]))
        }
    )
    request.state.operational_error_facts = {
        "exception_type": type(exc).__name__,
        "error_code": "request_validation_failed",
        "validation_error_count": len(errors),
        "validation_error_types": ", ".join(error_types[:20]),
        "validation_missing_fields": ", ".join(missing_fields[:20]),
    }
    return _request_error(request, "Check the submitted values and try again.", status_code=422)


async def friendly_unexpected_errors(request: Request, exc: Exception):
    """Return a safe support reference when an unexpected request error escapes a route."""

    reference_id = getattr(request.state, "support_reference", "") or f"ref-{uuid.uuid4().hex[:16]}"
    request_id = _safe_request_id(
        getattr(request.state, "request_id", "") or request.headers.get("x-request-id", "")
    )
    started = getattr(request.state, "request_started_at", None)
    duration_ms = int((time.perf_counter() - started) * 1000) if started else 0
    log_event(
        log,
        "http.request.failed",
        outcome="failed",
        request_id=request_id,
        reference_id=reference_id,
        method=request.method,
        path=request.url.path,
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        duration_ms=duration_ms,
        exception_type=type(exc).__name__,
        traceback=safe_exception_traceback((type(exc), exc, exc.__traceback__)),
    )
    outcome = request_failure(reference_id=reference_id)
    message = _PROMOTION_OUTCOME_UNKNOWN if _is_promotion_request(request) else outcome.message
    return _request_error(
        request,
        message,
        status_code=500,
        headers={"X-Request-ID": request_id, "X-Support-Reference": reference_id},
        reference_id=reference_id,
    )


class HealthStatus(BaseModel):
    status: Literal["ok"]


class ReadyStatus(BaseModel):
    status: Literal["ready", "unavailable"]


def health() -> HealthStatus:
    return HealthStatus(status="ok")


def ready(request: Request, response: Response) -> ReadyStatus:
    if not getattr(request.app.state, "ready", False):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return ReadyStatus(status="unavailable")
    try:
        execution = getattr(request.state, "execution", None)
        if execution is None:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return ReadyStatus(status="unavailable")
        with execution.sessions() as db:
            db.execute(text("SELECT 1"))
    except Exception:
        log.exception("Readiness database check failed")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return ReadyStatus(status="unavailable")
    return ReadyStatus(status="ready")


def _build_app(configuration: Settings, app_lifespan) -> FastAPI:
    instance = FastAPI(
        title=configuration.app_name,
        version=APP_VERSION,
        docs_url=None if configuration.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if configuration.is_production else "/openapi.json",
        lifespan=app_lifespan,
        root_path=resolve_deployment(compatibility_aliases=False).browser_mount,
    )
    instance.state.settings = configuration
    instance.state.ready = False
    instance.state.execution = None
    instance.state.runtime_lifecycle = "not_started"
    static = Path(__file__).resolve().parent / "static"
    instance.mount("/assets", MountedStaticFiles(directory=static), name="assets")
    instance.include_router(react_api_router)
    instance.add_api_route("/health", health, include_in_schema=False)
    instance.add_api_route("/ready", ready, include_in_schema=False)
    instance.add_api_route(
        "/admin/diagnostics/runs/{run_id}/report",
        diagnostic_report_api,
        methods=["GET"],
        include_in_schema=False,
    )
    instance.middleware("http")(security_and_session_middleware)
    instance.add_exception_handler(StarletteHTTPException, cast(Any, friendly_http_errors))
    instance.add_exception_handler(SubmissionsPaused, cast(Any, submissions_paused_error))
    instance.add_exception_handler(ActiveRunError, cast(Any, active_run_error))
    instance.add_exception_handler(
        ConnectionNotConfiguredError, cast(Any, connection_not_configured_error)
    )
    for error_type in (CsvTimestampPrecisionError, UnsupportedCsvTimestampError):
        instance.add_exception_handler(error_type, cast(Any, csv_timestamp_precision_error))
    instance.add_exception_handler(RequestValidationError, cast(Any, friendly_validation_errors))
    instance.add_exception_handler(Exception, cast(Any, friendly_unexpected_errors))
    instance.add_middleware(RuntimeOwnershipMiddleware)
    return instance


app = _build_app(settings, lifespan)
