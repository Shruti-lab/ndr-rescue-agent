"""FastAPI application factory.

Use `uvicorn ndr_rescue_agent.main:create_app --factory` (or the `ndr-rescue-agent` console script). There
is deliberately no module-level `app`, so importing this module never reads settings or opens the DB.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import chat as chat_api
from .api import console as console_api
from .api import eval as eval_api
from .api import webhooks as webhook_api
from .config import Settings, get_settings
from .brands import load_brands_or_defaults
from .ingest import Poller, WebhookIngest
from .llm import LlmFallback
from .logging_setup import configure_logging
from .orchestrator import Orchestrator
from .store import Store
from .timers import TimerLoop
from .tms import TmsClient

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
# Static pages load only their own scripts and styles: no inline code, no framing, no third parties.
_CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"


def _build_orchestrator(settings: Settings) -> tuple[Orchestrator, LlmFallback | None]:
    def tms_factory(api_key: str) -> TmsClient:
        return TmsClient(settings.tms_base_url or "", api_key, rate_per_min=settings.tms_rate_per_min)

    store = Store(settings.db_path)
    llm = None
    if settings.llm_enabled:  # without a key and endpoint the agent runs rules-only
        llm = LlmFallback(settings.llm_endpoint or "", settings.secret("llm_api_key") or "", settings.llm_model, store)
    orch = Orchestrator(
        store, tms_factory, default_api_key=settings.secret("tms_api_key"), fallback=llm,
        brands=load_brands_or_defaults(settings.brands_path),
    )
    return orch, llm


def create_app(*, settings: Settings | None = None, orchestrator: Orchestrator | None = None) -> FastAPI:
    settings = settings or get_settings()
    injected = orchestrator is not None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.log_level)
        llm: LlmFallback | None = None
        if not injected:
            orch, llm = _build_orchestrator(settings)
            _wire(app, orch)
        timers = TimerLoop(
            app.state.orch, reminder_after_min=settings.reminder_after_min, handoff_after_min=settings.handoff_after_min
        )
        tasks: list[asyncio.Task] = [asyncio.create_task(timers.run_forever(), name="ndr-timers")]
        key = settings.secret("tms_api_key")
        if settings.poller_enabled:
            if key and settings.tms_base_url:
                poller = Poller(app.state.orch, app.state.tms_factory, key, settings.poll_interval_min * 60)
                tasks.append(asyncio.create_task(poller.run_forever(), name="ndr-poller"))
            else:
                log.warning("poller enabled but TMS_BASE_URL or TMS_API_KEY missing; not started")
        log.info("startup", extra={"eval_hooks": settings.eval_hooks, "poller": len(tasks) > 1, "llm_enabled": settings.llm_enabled})
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if llm:
                await llm.aclose()
            log.info("shutdown")

    def _wire(app: FastAPI, orch: Orchestrator) -> None:
        app.state.orch = orch
        app.state.tms_factory = orch._tms_factory
        app.state.webhook = WebhookIngest(orch, orch._tms_factory, settings.secret("tms_api_key"))

    app = FastAPI(title="Dellivery NDR Rescue Agent", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    if injected:
        _wire(app, orchestrator)  # type: ignore[arg-type]

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = _CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, __: RequestValidationError) -> JSONResponse:
        # Generic body: FastAPI's default echoes the rejected input, which can include an API key.
        return JSONResponse({"error": "Invalid request"}, status_code=422)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error", extra={"error": type(exc).__name__})
        return JSONResponse({"error": "Internal error"}, status_code=500)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(webhook_api.router)
    app.include_router(chat_api.router)
    app.mount("/chat", StaticFiles(directory=WEB_DIR / "chat", html=True), name="chat")
    if settings.secret("console_token"):  # unconfigured means nothing is exposed
        app.include_router(console_api.router)
        app.mount("/console", StaticFiles(directory=WEB_DIR / "console", html=True), name="console")
    else:
        log.warning("CONSOLE_TOKEN not set; ops console disabled")
    if settings.eval_hooks:
        app.include_router(eval_api.router)
    return app
