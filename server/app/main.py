"""Composes the FastAPI app and exposes health, diagnostics, release, and WebSocket routes."""

# Wires settings, stores, and SessionManager into thin HTTP/WebSocket route handlers.
# Channel rules stay in domain/session modules; report and release persistence stay in their stores.

import asyncio
import logging
import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError

from .diagnostic_policy import control_server
from .diagnostics import (
    BATCH_MAX_BYTES,
    DiagnosticBatch,
    DiagnosticCapacity,
    DiagnosticConflict,
    DiagnosticCollectionClosed,
    DiagnosticReceipt,
    DiagnosticReport,
    DiagnosticStore,
    DiagnosticUploadLimiter,
)
from .releases import AppRelease, ReleaseStore
from .session import SessionManager
from .settings import Settings

_DIAGNOSTICS_RATE_WINDOW_SECONDS = 60
_DIAGNOSTICS_BUSY_RETRY_SECONDS = 1


def create_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or Settings()
    logging.getLogger("zenptt.server").setLevel(active_settings.log_level.upper())

    @asynccontextmanager
    async def lifespan(_application):
        try:
            await asyncio.to_thread(diagnostic_store.initialize)
        except OSError:
            logging.getLogger("zenptt.server").exception("diagnostic_storage_initialization_failed")
        async with control_server(diagnostic_store):
            yield

    application = FastAPI(
        title="ZenPTT",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    manager = SessionManager(active_settings)
    diagnostic_store = DiagnosticStore(
        active_settings.diagnostics_directory,
        active_settings.diagnostics_max_storage_bytes,
        allocated=True,
    )
    diagnostic_limiter = DiagnosticUploadLimiter(
        active_settings.diagnostics_max_uploads_per_minute,
        active_settings.diagnostics_max_uploads_per_client_per_minute,
        _DIAGNOSTICS_RATE_WINDOW_SECONDS,
    )
    diagnostic_saves = asyncio.Semaphore(active_settings.diagnostics_max_concurrent_saves)

    def diagnostic_save_finished(task: asyncio.Task) -> None:
        # Canceling HTTP cannot cancel an active filesystem thread. Keep its slot
        # until the write actually completes, including when voice cancels upload.
        diagnostic_saves.release()
        if not task.cancelled():
            error = task.exception()
            if isinstance(error, OSError):
                logging.getLogger("zenptt.server").error(
                    "diagnostic_report_storage_failed",
                    exc_info=(type(error), error, error.__traceback__),
                )
    application.state.session_manager = manager
    application.state.diagnostic_store = diagnostic_store
    application.state.diagnostic_upload_limiter = diagnostic_limiter
    release_store = ReleaseStore(active_settings.releases_directory)

    @application.middleware("http")
    async def limit_diagnostic_uploads(request: Request, call_next):
        if request.method == "POST" and request.url.path == "/diagnostics":
            client_key = request.client.host if request.client else "unknown"
            if not await diagnostic_limiter.allow(client_key):
                return JSONResponse(
                    {"detail": "Too many diagnostic reports"},
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(_DIAGNOSTICS_RATE_WINDOW_SECONDS)},
                )
        return await call_next(request)

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/diagnostics/policy")
    def diagnostic_policy() -> JSONResponse:
        return JSONResponse(
            diagnostic_store.policy(),
            headers={"Cache-Control": "no-store"},
        )

    @application.post(
        "/diagnostics",
        response_model=DiagnosticReceipt,
        status_code=status.HTTP_201_CREATED,
    )
    async def upload_diagnostics(request: Request) -> DiagnosticReceipt:
        admission = diagnostic_store.admission()
        content_length = request.headers.get("content-length")
        try:
            declared_size = int(content_length) if content_length else None
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Content-Length") from None
        if declared_size is not None and declared_size < 0:
            raise HTTPException(400, "Invalid Content-Length")
        if declared_size is not None and declared_size > active_settings.diagnostics_max_body_bytes:
            raise HTTPException(413, "Report is too large")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > active_settings.diagnostics_max_body_bytes:
                raise HTTPException(413, "Report is too large")
            body.extend(chunk)
        try:
            payload = json.loads(body)
            if isinstance(payload, dict) and payload.get("schemaVersion") == 2:
                if len(body) > BATCH_MAX_BYTES:
                    raise HTTPException(413, "Report is too large")
                report = DiagnosticBatch.model_validate(payload)
            else:
                report = DiagnosticReport.model_validate(payload)
        except (ValidationError, ValueError, UnicodeError, RecursionError):
            # Validation errors can contain the submitted private data.
            raise HTTPException(422, "Invalid diagnostic report") from None
        if diagnostic_saves.locked():
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Diagnostics server is busy",
                headers={"Retry-After": str(_DIAGNOSTICS_BUSY_RETRY_SECONDS)},
            )
        try:
            await diagnostic_saves.acquire()
            saving = asyncio.create_task(asyncio.to_thread(
                diagnostic_store.save, report, admission=admission, require_open=True,
            ))
            saving.add_done_callback(diagnostic_save_finished)
            report_id = await asyncio.shield(saving)
        except DiagnosticConflict:
            raise HTTPException(409, "Diagnostic batch ID already used") from None
        except DiagnosticCollectionClosed:
            raise HTTPException(403, "Diagnostic collection is closed or has changed") from None
        except DiagnosticCapacity:
            raise HTTPException(413, "Report exceeds storage capacity") from None
        except OSError:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Diagnostics storage unavailable",
            ) from None
        return DiagnosticReceipt(report_id=report_id)

    def published_release() -> AppRelease:
        release = release_store.latest()
        if release is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No APK release published")
        return release

    @application.get("/app/latest", response_model=AppRelease)
    def latest_app_release() -> AppRelease:
        return published_release()

    def release_response(release: AppRelease) -> FileResponse:
        return FileResponse(
            release_store.apk_path(release.version_code),
            media_type="application/vnd.android.package-archive",
            filename=f"ZenPTT-{release.version_name}.apk",
        )

    @application.get("/app/download", response_class=FileResponse)
    def download_app_release() -> FileResponse:
        return release_response(published_release())

    @application.get("/app/releases/{version_code}/download", response_class=FileResponse)
    def download_versioned_app_release(version_code: int) -> FileResponse:
        artifact = release_store.apk_path(version_code)
        if version_code < 1 or not artifact.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "APK release not found")
        return FileResponse(
            artifact,
            media_type="application/vnd.android.package-archive",
            filename=f"ZenPTT-{version_code}.apk",
        )

    @application.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await manager.handle(websocket)

    @application.websocket("/internal/echo/control")
    async def echo_control_endpoint(websocket: WebSocket) -> None:
        await manager.echo.handle_control(websocket)

    @application.get("/internal/echo/status")
    async def echo_status() -> dict[str, int | bool | str]:
        return manager.echo.status()

    return application


app = create_app()
